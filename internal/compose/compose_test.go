package compose

import (
	"slices"
	"strings"
	"testing"
)

func TestSecretName(t *testing.T) {
	for name, want := range map[string]bool{
		"DB_PASSWORD": true, "dbPassword": true, "MYSQL_PWD": true, "DB_PASS": true, "API_KEY": true, "apikey": true, "REDIS_AUTH": true,
		"JWT_SECRET": true, "GITHUB_TOKEN": true, "SENTRY_DSN": true, "--requirepass": true, "AWS_SECRET_ACCESS_KEY": true,
		"traefik.http.middlewares.auth.basicauth.users": true,
		"POSTGRES_PASSWORD_FILE":                        false, "KEYCLOAK_URL": false, "PASSIVE": false, "AUTHOR": false, "COMPASS": false, "DOMAIN": false,
		"AUTH_URL": false, "TOKEN_TTL": false, "PASSWORD_MIN_LENGTH": false, "LD_SUPERUSER_NAME": false, "KEY": true, "NAME": false,
		"traefik.http.middlewares.auth.forwardauth.address": false, "traefik.http.routers.token.rule": false,
	} {
		if SecretName(name) != want {
			t.Errorf("SecretName(%q) = %v", name, !want)
		}
	}
}

const planted = "planted-secret-7f3a"

func TestSecretsAreHidden(t *testing.T) {
	for name, text := range map[string]string{
		"map":          "services: {a: {environment: {DB_PASSWORD: planted-secret-7f3a}}}",
		"list":         "services:\n  a:\n    environment:\n      - DB_PASSWORD=planted-secret-7f3a\n",
		"flag":         "services:\n  a:\n    command: redis-server --requirepass planted-secret-7f3a\n",
		"flag list":    "services:\n  a:\n    command: [redis-server, --requirepass, planted-secret-7f3a]\n",
		"flag equals":  "services:\n  a:\n    command: [\"--password=planted-secret-7f3a\"]\n",
		"url":          "services:\n  a:\n    environment:\n      DATABASE: postgres://me:planted-secret-7f3a@db/x\n",
		"default":      "services:\n  a:\n    environment:\n      DB_PASSWORD: ${DB_PASSWORD:-planted-secret-7f3a}\n",
		"block scalar": "configs:\n  c:\n    content: |\n      user = a\n      password = planted-secret-7f3a\n",
		"secret block": "services:\n  a:\n    environment:\n      SECRET_KEY: |\n        line\n        planted-secret-7f3a\n",
		"private key":  "configs:\n  c:\n    content: |\n      -----BEGIN RSA PRIVATE KEY-----\n      planted-secret-7f3a\n      -----END RSA PRIVATE KEY-----\n",
		"comment":      "services:\n  a:\n    # password: planted-secret-7f3a\n    image: x\n",
		"anchor":       "x-env: &e\n  API_TOKEN: planted-secret-7f3a\nservices:\n  a:\n    environment: *e\n",
		"basic auth":   "services:\n  a:\n    labels:\n      - traefik.http.middlewares.m.basicauth.users=me:planted-secret-7f3a\n",
	} {
		safe, found, err := HideInYAML(text)
		if err != nil || strings.Contains(safe, planted) || len(found) == 0 {
			t.Errorf("%s: found %v, err %v:\n%s", name, found, err, safe)
		}
	}
}

func TestHarmlessTextIsUntouched(t *testing.T) {
	text := "services:\n  a:\n    image: x   # keep   my spacing\n\n    environment: {DB_PASSWORD: '${DB_PASSWORD:?set it}', TOKEN: $TOKEN, KEY: CHANGE_ME, POSTGRES_PASSWORD_FILE: /run/secrets/pw}\n    secrets: [db_password]\n    labels: ['traefik.http.routers.a.middlewares=auth@docker']\n"
	if safe, found, err := HideInYAML(text); err != nil || safe != text || len(found) > 0 {
		t.Errorf("found %v, err %v:\n%s", found, err, safe)
	}
}

func TestEnv(t *testing.T) {
	env, ok := Env("DOMAIN=example.org\nDB_PASSWORD='" + planted + "'\nURL=http://me:" + planted + "@h/\nSECRET_KEY=\"a\n" + planted + "\"\nNEW_TOKEN=CHANGE_ME\n")
	safe := HideInEnv(env)
	if !ok || safe["DOMAIN"] != "example.org" || safe["NEW_TOKEN"] != Placeholder || safe["DB_PASSWORD"] != Hidden {
		t.Errorf("%v %v", ok, safe)
	}
	for name, value := range safe {
		if strings.Contains(value, planted) {
			t.Errorf("%s shows the secret: %s", name, value)
		}
	}
	if _, err := WriteEnv(map[string]string{"DB_PASSWORD": planted}); err == nil || strings.Contains(err.Error(), planted) {
		t.Errorf("a secret from the model must be refused without quoting it: %v", err)
	}
	text, err := WriteEnv(map[string]string{"A": "x $y #z", "DB_PASSWORD": Placeholder})
	if back, _ := Env(text); err != nil || back["A"] != "x $y #z" || back["DB_PASSWORD"] != Placeholder {
		t.Errorf("%q does not read back: %v %v", text, back, err)
	}
}

func check(t *testing.T, text string, env map[string]string, taken ...Router) Report {
	t.Helper()
	report, err := Check(t.Context(), "demo", []string{text}, env, map[string]string{"GLOBAL": "g"}, taken)
	if err != nil {
		t.Fatal(err)
	}
	return report
}

func TestWarnings(t *testing.T) {
	report := check(t, `
services:
  a:
    image: x
    privileged: ${PRIV}
    pid: host
    cap_add: [SYS_ADMIN]
    environment: {A: "${UNSET}", B: "${WITH_DEFAULT:-b}", C: "${EMPTY_DEFAULT:-}", D: "${GLOBAL}", E: "${SET}"}
    volumes: ["/var/run/docker.sock:/var/run/docker.sock", "/etc:/host", "/etc/localtime:/etc/localtime:ro", "./data:/data"]
    labels: ["traefik.http.routers.r.rule=Host(`+"`${SET}.test`"+`)"]
volumes: {root: {driver_opts: {type: none, o: bind, device: /}}}
`, map[string]string{"PRIV": "true", "SET": "app", "PW": Placeholder}, Router{"other", "Host( `app.test` )", "web-1"}, Router{"free", "Host(`b.test`)", "web-2"})
	all := strings.Join(report.Warnings, "\n")
	for _, want := range []string{"empty: UNSET.", "privileged", "pid namespace", "SYS_ADMIN", "Docker socket", "host path /etc.", "already used by web-1", "host path /."} {
		if !strings.Contains(all, want) {
			t.Errorf("no warning about %q in:\n%s", want, all)
		}
	}
	if !strings.Contains(report.Warnings[len(report.Warnings)-1], "UNSET") {
		t.Error("the least important warning comes last")
	}
	if len(report.Warnings) != 8 {
		t.Errorf("%d warnings:\n%s", len(report.Warnings), all)
	}
	if !slices.Equal(report.Waiting, []string{"PW"}) {
		t.Errorf("waiting: %v", report.Waiting)
	}
}

func TestLoadErrors(t *testing.T) {
	for text, want := range map[string]string{
		"services: {a: {image: x, environment: {P: '${P:?set the password}'}}}": "set the password",
		"services: {a: {image: x, not_a_key: 1}}":                               "not_a_key",
		"services: [": "not valid YAML",
	} {
		if _, err := Check(t.Context(), "demo", []string{text}, nil, nil, nil); err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("%s: %v", text, err)
		}
	}
	_, err := Check(t.Context(), "demo", []string{"services: {a: {image: x, ports: ['${DB_PASSWORD}']}}"}, map[string]string{"DB_PASSWORD": planted}, nil, nil)
	if err == nil || strings.Contains(err.Error(), planted) {
		t.Errorf("the error must exist and not quote the value: %v", err)
	}
}

func TestHiddenWaysToTheHost(t *testing.T) {
	report := check(t, `
services:
  a:
    image: "x/${DB_PASSWORD}"
    environment: {SOME_KEY: CHANGE_ME}
    volumes: ["../other:/a", "./mine:/b", "../../../../../../../../../../etc:/c", "/etc/${DB_PASSWORD}:/d"]
    post_start: [{command: x, privileged: true}]
configs: {c: {file: /etc/shadow}, ok: {file: ./c.conf}}
`, map[string]string{"DB_PASSWORD": planted})
	all := strings.Join(append(report.Warnings, report.Services...), "\n")
	for _, want := range []string{"outside the project's folder (../other)", "mounts the host path /etc.", "privileged hook", "Config c is the host path /etc/shadow", "/etc/[hidden]", "x/[hidden]"} {
		if !strings.Contains(all, want) {
			t.Errorf("no %q in:\n%s", want, all)
		}
	}
	if len(report.Warnings) != 5 || len(report.Waiting) != 1 || strings.Contains(all, planted) {
		t.Errorf("waiting %v, warnings:\n%s", report.Waiting, all)
	}
}

func TestSecretsInOtherFiles(t *testing.T) {
	for name, text := range map[string]string{
		"config.xml":  "<Config><Port>7878</Port><ApiKey>" + planted + "</ApiKey></Config>",
		"a.json":      `{"port":7878,"api_key":"` + planted + `","x":[{"password": "` + planted + `"}]}`,
		"broken.json": `{"port":7878,"api_key":"a\"` + planted + `","x":[{"password": "` + planted + `"}`,
		"a.toml":      "port = 7878\npassword = \"" + planted + "\"\n",
		"b.toml":      "db = { port = 7878, password=\"" + planted + "\" }",
		"a.log":       `{"port":7878,"token":"` + planted + `"}`,
	} {
		if safe := HideInFile(name, text); strings.Contains(safe, planted) || !strings.Contains(safe, "7878") {
			t.Errorf("%s: %s", name, safe)
		}
	}
}

// What agents really wrote for a correct file.
func TestCorrectFilesAreAccepted(t *testing.T) {
	for _, line := range []string{
		"environment: [\"LD_SUPERUSER_PASSWORD=${LD_SUPERUSER_PASSWORD:?Set the admin password in Arcane}\"]",
		"environment: {LD_SUPERUSER_PASSWORD: \"${LD_SUPERUSER_PASSWORD:?Password: set it in Arcane}\"}",
		"command: app --password ${DB_PASSWORD:?Set the password} --port 80",
		"env_file: .env",
	} {
		text := "services:\n  a:\n    image: x\n    " + line + "\n"
		if safe, found, err := HideInYAML(text); err != nil || len(found) > 0 || safe != text {
			t.Errorf("%s: %v %v", line, found, err)
		}
	}
	if safe, _, _ := HideInYAML("services: {a: {environment: [\"DB_PASSWORD=${DB_PASSWORD:-two " + planted + "}\"]}}"); strings.Contains(safe, planted) {
		t.Errorf("a default value is a secret: %s", safe)
	}
	for _, value := range []string{"CHANGE_ME", " CHANGE_ME\n", "'CHANGE_ME'", "\"CHANGE_ME\"", "CHANGE_ME # set in Arcane", "CHANGE_ME_IN_ARCANE", "***", "[hidden]", "«redacted-secret»"} {
		if text, err := WriteEnv(map[string]string{"DB_PASSWORD": value}); err != nil || text != "DB_PASSWORD='CHANGE_ME'\n" {
			t.Errorf("%q: %q %v", value, text, err)
		}
	}
}

func TestOverrideFileIsChecked(t *testing.T) {
	report, err := Check(t.Context(), "demo", []string{"services: {a: {image: x}}", "services: {a: {privileged: true, environment: {A: $NOPE}}}"}, nil, nil, nil)
	if all := strings.Join(report.Warnings, " "); err != nil || !strings.Contains(all, "privileged") || !strings.Contains(all, "NOPE") {
		t.Error(report, err)
	}
}

func TestSetEnv(t *testing.T) {
	text := "# my settings\nDOMAIN=old.test\nexport DB_PASSWORD=" + planted + " # mine\nURL=http://${DOMAIN}/\nLAST=1"
	edit, err := SetEnv(text, map[string]string{"DOMAIN": "new.test", "DB_PASSWORD": "CHANGE_ME", "NEW_TOKEN": "CHANGE_ME", "LAST": "1"}, []string{"ABSENT"})
	want := "# my settings\nDOMAIN='new.test'\nexport DB_PASSWORD=" + planted + " # mine\nURL=http://${DOMAIN}/\nLAST=1\nNEW_TOKEN='CHANGE_ME'\n"
	if err != nil || edit.Text != want || !slices.Equal(edit.Kept, []string{"DB_PASSWORD"}) || len(edit.Changes) != 2 {
		t.Errorf("%v %q", err, edit)
	}
	edit, err = SetEnv(text, map[string]string{"A": "$x"}, []string{"DB_PASSWORD", "LAST"})
	if err != nil || edit.Text != "# my settings\nDOMAIN=old.test\nURL=http://${DOMAIN}/\nA='$x'\n" || strings.Contains(strings.Join(edit.Changes, ""), planted) {
		t.Errorf("%v %q", err, edit)
	}
	for name, bad := range map[string]string{"several lines": "KEY=\"a\nb\"\nX=1\n", "twice": "KEY=1\nKEY=2\n"} {
		if edit, err := SetEnv(bad, nil, []string{"KEY"}); err == nil || edit.Text != bad {
			t.Errorf("%s: %q must stay as it is: %v", name, edit.Text, err)
		}
	}
	if _, err := SetEnv(text, map[string]string{"DB_PASSWORD": "hunter2"}, nil); err == nil {
		t.Error("an agent set a password")
	}
}

func TestDiff(t *testing.T) {
	before, after := "a\nb\nc\nd\ne\n", "a\nB\nc\nd\nnew\ne\n"
	if got := Diff(before, after, 10); !slices.Equal(got, []string{"- b", "+ B", "+ new"}) {
		t.Error(got)
	}
	if got := Diff(before, after, 1); len(got) != 2 || !strings.Contains(got[1], "2 more") {
		t.Error(got)
	}
	if got := Diff(before, before, 1); got != nil {
		t.Error(got)
	}
}

func TestCommentsInSentences(t *testing.T) {
	text := "# password: ask the user for it\n# DB_PASSWORD=" + planted + "\n# url: postgres://me:" + planted + "@db or so\nservices: {}\n"
	safe, _, err := HideInYAML(text)
	if err != nil || !strings.Contains(safe, "ask the user for it") || strings.Contains(safe, planted) {
		t.Errorf("%v\n%s", err, safe)
	}
}
