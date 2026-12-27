package compose

import (
	"strings"
	"testing"
)

const conf = "port = 80\npassword = hunter2abc\nhost = web\nurl = http://me:hunter2abc@db/x\n"

const yml = "# main\ndb:\n  password: hunter2abc\n  user: 'me'\ntokens:\n  - hunter2abc\nserver:\n  port: 8080   # keep\n\n  host: web\n"

func TestReplace(t *testing.T) {
	for _, test := range []struct{ name, file, text, old, new, want string }{
		{"one line", "a.conf", conf, "port = 80", "port = 81", strings.Replace(conf, "80", "81", 1)},
		{"several lines", "a.conf", "a\nb\nc\n", "a\nb", "x", "x\nc\n"},
		{"add a line", "a.conf", conf, "host = web\n", "host = web\nmore = 1\n", strings.Replace(conf, "web\n", "web\nmore = 1\n", 1)},
		{"remove a line", "a.conf", conf, "host = web\n", "", strings.Replace(conf, "host = web\n", "", 1)},
		{"indentation", "a.conf", "a\n  b\n", "  b", "    b", "a\n    b\n"},
		{"a placeholder", "a.conf", conf, "host = web", "api_key = CHANGE_ME", strings.Replace(conf, "host = web", "api_key = CHANGE_ME", 1)},
		{"an empty file", "a.conf", "", "", "x\n", "x\n"},
		{"YAML that is shown differently", "a.yml", yml, "port: 8080", "port: 9090", strings.Replace(yml, "8080", "9090", 1)},
		{"YAML, a new line", "a.yml", yml, "user: 'me'", "user: you", strings.Replace(yml, "'me'", "you", 1)},
		{"an .env file with comments", "app.env", "# c\nB=2\nA=1\nDB_PASSWORD=hunter2abc\n", "A=1", "A=3", "# c\nB=2\nA=3\nDB_PASSWORD=hunter2abc\n"},
		{"text that also stands in a secret", "a.conf", "password = webhunter2\nhost = web\n", "web", "app", "password = webhunter2\nhost = app\n"},
		{"spaces that also stand in a secret", "a.conf", "password = 'x  y7hunter'\nhost =  y7\n", "  y7", " y7", "password = 'x  y7hunter'\nhost = y7\n"},
	} {
		got, before, after, err := Replace(test.file, test.text, []Edit{{test.old, test.new}})
		if err != nil || got != test.want {
			t.Errorf("%s: %q %v", test.name, got, err)
		}
		if before != HideInFile(test.file, test.text) || strings.Contains(after, "hunter2") || !strings.Contains(after, test.new) {
			t.Errorf("%s: shown as %q", test.name, after)
		}
	}
	if got, _, _, err := Replace("a.conf", conf, []Edit{{"port = 80", "port = 81"}, {"port = 81", "port = 82"}}); err != nil || !strings.HasPrefix(got, "port = 82\npass") {
		t.Errorf("one after the other: %q %v", got, err)
	}
}

func TestReplaceRefuses(t *testing.T) {
	for _, test := range []struct{ name, file, text, old, new, says string }{
		{"missing text", "a.conf", conf, "nope", "x", "occurs 0 times"},
		{"text that is not unique", "a.conf", "a\na\n", "a", "b", "occurs 2 times"},
		{"no text", "a.conf", conf, "", "x", "times"},
		{"a guess", "a.conf", conf, "hunter2", "x", "occurs 0 times"},
		{"a new secret", "a.conf", conf, "host = web", "api_key = s3cretvalue9", "CHANGE_ME"},
		{"a new secret in YAML", "a.yml", yml, "host: web", "password: s3cretvalue9", "CHANGE_ME"},
		{"the mark of a secret", "a.conf", conf, "host = web", "host = [hidden]", "hidden value"},
		{"a hidden value", "a.conf", conf, "password = [hidden]", "password = CHANGE_ME", "hidden value"},
		{"the name of a secret", "a.conf", conf, "password =", "note =", "hidden value"},
		{"a longer secret", "a.conf", conf, "password = ", "password = x", "hidden value"},
		{"a line joined with a secret", "a.conf", conf, "port = 80\n", "port = 80", "hidden value"},
		{"the name above a secret", "a.yml", yml, "tokens:", "items:", "cannot be made"},
		{"a file that is hidden", "secrets/db.txt", "hunter2abc\n", "hunter", "x", "completely"},
		{"a secret in a comment of an .env file", "app.env", "A=1\nB=2\n", "B=2", "B=3\n# DB_PASSWORD=s3cretvalue9", "CHANGE_ME"},
		{"an .env file that breaks", "app.env", "A=1\nDB_PASSWORD=hunter2abc\n", "A=1", "A='1", "CHANGE_ME"},
	} {
		got, before, after, err := Replace(test.file, test.text, []Edit{{test.old, test.new}})
		if err == nil || !strings.Contains(err.Error(), test.says) || strings.Contains(err.Error(), "hunter2abc") || got+before+after != "" {
			t.Errorf("%s: %q %v", test.name, got, err)
		}
	}
	if got, _, _, err := Replace("a.conf", conf, []Edit{{"port = 80", "port = 81"}, {"nope", ""}}); err == nil || !strings.Contains(err.Error(), "edit 2") || got != "" {
		t.Errorf("all or nothing: %q %v", got, err)
	}
}

// Whatever a secret is, an agent gets the same answer.
func TestReplaceTellsNothingAboutSecrets(t *testing.T) {
	for _, file := range []string{"a.conf", "a.yml", "a.env"} {
		for _, edit := range []Edit{{"web", "app"}, {"hunter2", "x"}, {"web", "web "}, {"host", "note"}, {"assword", "x"}, {"p", "q"}} {
			answers := map[string]bool{}
			for _, secret := range []string{"hunter2abc", "webhunter9", "xweb7hosty", "12p4p5p6pp", "assword77x"} {
				text := map[string]string{"a.conf": "password = " + secret + "\nhost = web\n", "a.yml": "password: " + secret + "\nhost: web\n", "a.env": "PASSWORD=" + secret + "\nhost=web\n"}[file]
				got, before, after, err := Replace(file, text, []Edit{edit})
				if err == nil && !strings.Contains(got, secret) {
					t.Errorf("%s %v changed the secret %s: %q", file, edit, secret, got)
				}
				answers[before+after+errorText(err)] = true
			}
			if len(answers) != 1 {
				t.Errorf("%s %v: %d different answers: %v", file, edit, len(answers), answers)
			}
		}
	}
}

func errorText(err error) string {
	if err == nil {
		return ""
	}
	return err.Error()
}

func TestNewFileAndMove(t *testing.T) {
	for content, fine := range map[string]bool{"port = 80\n": true, "password = CHANGE_ME\n": true, "password = s3cretvalue9\n": false, "password = [hidden]\n": false} {
		if err := NewFile("a.conf", content); (err == nil) != fine {
			t.Errorf("%q: %v", content, err)
		}
	}
	if NewFile("app.env", "A=1\n# DB_PASSWORD=s3cretvalue9\n") == nil || NewFile("app.env", "# mine\nDB_PASSWORD=CHANGE_ME\n") != nil {
		t.Error("a comment of an .env file is not shown, but written")
	}
	for content, fine := range map[string]bool{"CHANGE_ME\n": true, "anything": false} {
		if err := NewFile("secrets/db.txt", content); (err == nil) != fine {
			t.Errorf("secrets/db.txt %q: %v", content, err)
		}
	}
	for _, test := range []struct {
		from, to, text string
		reveals        bool
	}{
		{"a.conf", "b/a.conf", conf, false}, {"a.yml", "b.yml", yml, false}, {"notes.txt", "secrets/notes.txt", "hello", false}, {"a.env", "a.txt", "# c\nB=2\nA=1\n", false},
		{"secrets/db.txt", "notes.txt", "hunter2abc\n", true}, {"api_token", "readme", "hunter2abc", true}, {"secrets/a.conf", "a.conf", "hunter2abc\n", true},
	} {
		if Reveals(test.from, test.to, test.text) != test.reveals {
			t.Errorf("%s to %s: %v", test.from, test.to, !test.reveals)
		}
	}
}
