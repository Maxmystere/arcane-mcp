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
		"TS_AUTHKEY": true, "APP_KEYS": true, "DBPASS": true, "DB_PW": true, "CREDS_IV": true, "JWT": true, "ACCESSKEY": true, "BYPASS": false, "HOTKEY": false, "WEBHOOK_URL": false,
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

func newEnv(env map[string]string) (string, error) {
	edit, err := SetEnv("", env, nil)
	return edit.Text, err
}

func TestEnv(t *testing.T) {
	env, ok := Env("DOMAIN=example.org\nDB_PASSWORD='"+planted+"'\nURL=http://me:"+planted+"@h/\nSECRET_KEY=\"a\n"+planted+"\"\nNEW_TOKEN=CHANGE_ME\n", nil)
	safe := HideInEnv(env)
	if !ok || safe["DOMAIN"] != "example.org" || safe["NEW_TOKEN"] != Placeholder || safe["DB_PASSWORD"] != Hidden {
		t.Errorf("%v %v", ok, safe)
	}
	for name, value := range safe {
		if strings.Contains(value, planted) {
			t.Errorf("%s shows the secret: %s", name, value)
		}
	}
	if _, err := newEnv(map[string]string{"DB_PASSWORD": planted}); err == nil || strings.Contains(err.Error(), planted) {
		t.Errorf("a secret from the model must be refused without quoting it: %v", err)
	}
	text, err := newEnv(map[string]string{"A": "x $y #z", "DB_PASSWORD": Placeholder})
	if back, _ := Env(text, nil); err != nil || back["A"] != "x $y #z" || back["DB_PASSWORD"] != Placeholder {
		t.Errorf("%q does not read back: %v %v", text, back, err)
	}
}

func check(t *testing.T, text string, env map[string]string) Report {
	t.Helper()
	report, err := Check(t.Context(), "demo", []string{text}, env, map[string]string{"GLOBAL": "g"})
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
volumes: {root: {driver_opts: {type: none, o: bind, device: /}}}
`, map[string]string{"PRIV": "true", "SET": "app", "PW": Placeholder})
	all := strings.Join(report.Warnings, "\n")
	for _, want := range []string{"empty: UNSET.", "privileged", "pid namespace", "SYS_ADMIN", "Docker socket", "host path /etc.", "host path /."} {
		if !strings.Contains(all, want) {
			t.Errorf("no warning about %q in:\n%s", want, all)
		}
	}
	if !strings.Contains(report.Warnings[len(report.Warnings)-1], "UNSET") {
		t.Error("the least important warning comes last")
	}
	if len(report.Warnings) != 7 {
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
		if _, err := Check(t.Context(), "demo", []string{text}, nil, nil); err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("%s: %v", text, err)
		}
	}
	_, err := Check(t.Context(), "demo", []string{"services: {a: {image: x, ports: ['${DB_PASSWORD}']}}"}, map[string]string{"DB_PASSWORD": planted}, nil)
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
		if text, err := newEnv(map[string]string{"DB_PASSWORD": value}); err != nil || text != "DB_PASSWORD='CHANGE_ME'\n" {
			t.Errorf("%q: %q %v", value, text, err)
		}
	}
}

func TestOverrideFileIsChecked(t *testing.T) {
	report, err := Check(t.Context(), "demo", []string{"services: {a: {image: x}}", "services: {a: {privileged: true, environment: {A: $NOPE}}}"}, nil, nil)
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
	if got := Diff(before, after); !slices.Equal(got, []string{"- b", "+ B", "+ new"}) {
		t.Error(got)
	}
	if got := Diff(before, before); got != nil {
		t.Error(got)
	}
	before = "services:\n  web:\n    image: x\n    environment:\n    - A=1\n    - B=2\n  db:\n    image: y\nvolumes: {}\n"
	after = "services:\n  web:\n    image: x\n    environment:\n    - A=1\n    - B=3\n\n  db:\n    image: y\n  new:\n    image: z\nvolumes: {}\n"
	if got := strings.Join(Diff(before, after), "\n"); got != "@ services > web > environment\n-     - B=2\n+     - B=3\n@ services\n+   new:\n+     image: z" {
		t.Error(got)
	}
	after = strings.Replace(before, "  db:", "    - C=4\n  new:\n    image: z\n  db:", 1)
	if got := strings.Join(Diff(before, after), "\n"); got != "@ services > web > environment\n+     - C=4\n@ services\n+   new:\n+     image: z" {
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

func TestSecretsInText(t *testing.T) {
	for _, text := range []string{
		"postgres://app:pa/" + planted + "@db/app", "postgres://app:p@" + planted + "@db/app", "https://x.io/hook?chat=1&token=" + planted,
		"https://hooks.slack.com/services/T00/B00/" + planted, "https://discord.com/api/webhooks/12/" + planted, "https://api.telegram.org/bot12:" + planted + "/x",
		"Server=db;User Id=sa;Password=" + planted + ";", "2026-01-02T03:04:05Z Initial admin password: " + planted, "INFO password:" + planted,
		"GET / Authorization: Bearer " + planted, `{"msg":"{\"password\":\"` + planted + `\"}"}`, "requirepass " + planted, "mysqladmin ping -uroot -p" + planted,
		"curl -u admin:" + planted + " http://x", "run --password  " + planted, "run --user --password " + planted, `<add key="Password" value="` + planted + `"/>`,
		`level=info password="my ` + planted + `" y`, "define('DB_PASSWORD', '" + planted + "');", "PASSWORD=a " + planted, `{"a": 1, "token":12, "password":"x\"` + planted + `"}`,
	} {
		if safe := HideInText(text); strings.Contains(safe, planted) || !strings.Contains(safe, Hidden) {
			t.Errorf("%s -> %s", text, safe)
		} else if again := HideInText(safe); again != safe {
			t.Errorf("not stable: %s -> %s", safe, again)
		}
	}
}

func TestSecretFiles(t *testing.T) {
	for name, text := range map[string]string{
		"secrets/db_password.txt": planted, "secrets.yaml": "wifi: " + planted, "redis.conf": "requirepass " + planted + "\nmasterauth " + planted,
		".env": "A=1\nDB_PASSWORD=\"x\n" + planted + "\"\nDB_TOKEN='$" + planted + "'\n", "app.env": "DB_PASSWORD=" + planted + "\nSMTP=${DB_PASSWORD}\n",
		"two.yaml": "a: 1\n---\npassword: " + planted,
	} {
		if safe := HideInFile(name, text); strings.Contains(safe, planted) {
			t.Errorf("%s: %s", name, safe)
		}
	}
	if safe := HideInFile("config/app.yml", "port: 1 # x\n"); safe != "port: 1 # x\n" {
		t.Error(safe)
	}
}

func TestUsualComposeLinesAreAccepted(t *testing.T) {
	for _, line := range []string{
		"volumes: [\"secrets:/run/x\", \"keys:/keys\", \"./pass:/pass\"]", "image: ghcr.io/x/my-token:1.2",
		"healthcheck: {test: \"mysqladmin ping -uroot -p$$MYSQL_ROOT_PASSWORD || exit 1\"}", "healthcheck: {test: \"redis-cli --pass $$REDIS_PASSWORD ping\"}",
		"environment: {DATABASE_URL: \"postgres://app:${DB_PASSWORD:?set: it}@db:5432/app\", WEBHOOK_URL: \"https://n8n.example.org/\"}",
		"environment: [\"FEED=http://rss:1200/user/@name\", \"CONN=Server=db;Password=${DB_PASSWORD}\"]",
		"labels: [\"traefik.http.middlewares.m.headers.customrequestheaders.Authorization=Bearer ${TOKEN}\"]",
	} {
		text := "services:\n  auth:\n    " + line + "\n"
		if safe, found, err := HideInYAML(text); err != nil || len(found) > 0 {
			t.Errorf("%s: %v %v\n%s", line, found, err, safe)
		}
	}
	if report := check(t, "services: {auth: {image: 'x/my-token:1.2'}}", nil); report.Services[0] != "auth: x/my-token:1.2" {
		t.Error(report.Services)
	}
}

func TestOneDocumentAndAliases(t *testing.T) {
	two := "services: {a: {image: x}}\n---\nservices: {a: {environment: {DB_PASSWORD: " + planted + "}}}\n"
	if _, _, err := HideInYAML(two); err == nil {
		t.Error("the second document was not looked at")
	}
	if _, err := Check(t.Context(), "demo", []string{two}, nil, nil); err == nil {
		t.Error("the second document was not checked")
	}
	if safe, found, _ := HideInYAML("x-pw: &pw " + planted + "\nservices: {a: {environment: {DB_PASSWORD: *pw}}}\n"); strings.Contains(safe, planted) || len(found) == 0 {
		t.Error(safe)
	}
}

func TestHiddenTextNeverReplacesASecret(t *testing.T) {
	text := "DATABASE_URL=postgres://app:" + planted + "@db/app\nOPTS='--password " + planted + "'\n"
	for name, value := range map[string]string{"DATABASE_URL": "postgres://[hidden]@db/app", "OPTS": "--password [hidden]"} {
		if edit, err := SetEnv(text, map[string]string{name: value}, nil); err != nil || edit.Text != text || !slices.Equal(edit.Kept, []string{name}) {
			t.Errorf("%s: %v %q", name, err, edit)
		}
	}
	if edit, err := SetEnv(text, map[string]string{"DATABASE_URL": "postgres://app:CHANGE_ME@db/app"}, nil); err != nil || edit.Text != text {
		t.Errorf("%v %q", err, edit)
	}
	if _, err := SetEnv(text, map[string]string{"NEW": "postgres://[hidden]@db/app"}, nil); err == nil {
		t.Error("[hidden] was saved")
	}
	if safe := HideValues("x abcdef y", map[string]string{"A_KEY": "abcd", "B_KEY": "abcdef"}); safe != "x [hidden] y" {
		t.Error(safe)
	}
}

func TestMoreWaysToTheHost(t *testing.T) {
	for line, want := range map[string]string{
		"pre_start: [{image: y, privileged: true, volumes: ['/:/host'], command: [x]}]": "pre_start hook that runs privileged", "use_api_socket: true": "Docker socket",
		"volumes_from: ['container:arcane']": "all volumes of the container arcane", "device_cgroup_rules: ['b *:* rwm']": "host devices",
		"build: {context: ../x}": "built from a path outside", "build: {context: ., privileged: true}": "extra rights", "env_file: [../other/.env]": "reads variables from a path outside",
		"volumes: ['/home/me/.ssh:/x']": "/home/me/.ssh", "volumes: ['/var/spool/cron:/x']": "/var/spool/cron", "pid: container:arcane": "namespace of the container arcane",
		"privileged: true\n    profiles: [z]": "privileged", "volumes: ['v:/v']\nvolumes:\n  v: {driver_opts: {type: overlay, device: overlay, o: 'lowerdir=/,upperdir=/tmp/u'}}": "shows host folders",
	} {
		if report := check(t, "services:\n  a:\n    image: x\n    "+line+"\n", nil); !strings.Contains(strings.Join(report.Warnings, "\n"), want) {
			t.Errorf("%s: %q", line, report.Warnings)
		}
	}
	if report := check(t, "services: {a: {image: x, build: ., env_file: [.env], volumes: ['/home/me/app:/a', '/srv/x:/b'], network_mode: 'service:b'}, b: {image: y}}", nil); len(report.Warnings) != 0 {
		t.Error(report.Warnings)
	}
}

func TestDefaultValuesAreSecrets(t *testing.T) {
	for _, line := range []string{"P: ${DB_PASSWORD:-" + planted + "}", "URL: http://x/${API_KEY-" + planted + "}"} {
		safe, found, err := HideInYAML("services: {}\nx-e:\n  " + line + "\n")
		if err != nil || strings.Contains(safe, planted) || len(found) == 0 || !strings.Contains(safe, "-[hidden]}") {
			t.Errorf("%s: %v %v %s", line, found, err, safe)
		}
	}
	for _, line := range []string{"P: ${DOMAIN:-example.org}", "P: ${DB_PASSWORD:-}", "P: ${ENABLE_AUTH:-true}", "P: ${DB_PASSWORD:-$OTHER}", "C: run ${REDIS_PASSWORD:+--requirepass $REDIS_PASSWORD}"} {
		if safe, found, err := HideInYAML("x-e:\n  " + line + "\n"); err != nil || len(found) > 0 {
			t.Errorf("%s: %v %v %s", line, found, err, safe)
		}
	}
}

// Only the default value is a secret. What cannot be told apart from it stays hidden as a whole.
func TestDefaultOfASecret(t *testing.T) {
	for line, want := range map[string]string{
		"DB_PASSWORD: ${DB_PASSWORD:-" + planted + "}": "DB_PASSWORD: ${DB_PASSWORD:-[hidden]}", "DB_PASSWORD: ${PG-" + planted + "}": "DB_PASSWORD: ${PG-[hidden]}",
		`DB_PASSWORD: ${DB_PASSWORD:-"` + planted + `"}`: "DB_PASSWORD: ${DB_PASSWORD:-[hidden]}", "DB_PASSWORD: ${DB_PASSWORD:-a$B" + planted + "}": "DB_PASSWORD: ${DB_PASSWORD:-[hidden]}",
		"- DB_PASSWORD=${DB_PASSWORD:-" + planted + "}": "- DB_PASSWORD=${DB_PASSWORD:-[hidden]}", "- DB_PASSWORD=${PG:-" + planted + "}": "- DB_PASSWORD=${PG:-[hidden]}",
		"URL: postgres://u:${DB_PASSWORD:-" + planted + "}@db": "URL: postgres://u:${DB_PASSWORD:-[hidden]}@db", "C: x --password ${DB_PASSWORD:-" + planted + "}": "C: x --password ${DB_PASSWORD:-[hidden]}",
		"DB_PASSWORD: ${DB_PASSWORD:-x}" + planted: `DB_PASSWORD: "[hidden]"`, "DB_PASSWORD: ${DB_PASSWORD:-" + planted + "}!}": `DB_PASSWORD: "[hidden]"`,
		"DB_PASSWORD: ${A:-${B:-" + planted + "}}": `DB_PASSWORD: "[hidden]"`, "DB_PASSWORD: ${A:-}" + planted: `DB_PASSWORD: "[hidden]"`,
		"DB_PASSWORD: " + planted + "${DB_PASSWORD:-x}": `DB_PASSWORD: "[hidden]"`, "DB_PASSWORD: ${DB_PASSWORD:-}!%^&": `DB_PASSWORD: "[hidden]"`, "DB_PASSWORD: ${A:-}$$" + planted: `DB_PASSWORD: "[hidden]"`,
		"URL: https://ghp_" + planted + ":${API_KEY:-}@git": "URL: https://[hidden]@git", "URL: https://ghp_" + planted + ":${API_KEY:-x}@git": "URL: https://[hidden]@git",
		"URL: https://${GIT_USER:-ghp_" + planted + "}:${GIT_PASS:-}@git": "URL: https://[hidden]@git", "DB_PASSWORD: ${A:-}$$Planted7": `DB_PASSWORD: "[hidden]"`,
		"# run x ${DB_PASSWORD:-" + planted + "} now\n  a: b": "# run x ${DB_PASSWORD:-[hidden]} now",
		"- DB_PASSWORD=${DB_PASSWORD:-CHANGE_ME}":             "- DB_PASSWORD=${DB_PASSWORD:-[hidden]}", `- DB_PASSWORD="${PG:-` + planted + `}"`: `- DB_PASSWORD="${PG:-[hidden]}"`, "- DB_PASSWORD=${PG:-" + planted + "}!}": "- DB_PASSWORD=[hidden]",
		"URL: postgres://u:${PG:-" + planted + "}@db/${NAME:-app}": "URL: postgres://u:${PG:-[hidden]}@db/${NAME:-app}", "URL: postgres://u:${DB_PASSWORD:-CHANGE_ME}@db": "URL: postgres://u:${DB_PASSWORD:-[hidden]}@db",
		"URL: https://${GIT:-" + planted + "}@git": "URL: https://${GIT:-[hidden]}@git", "URL: https://ghp_" + planted + ":${PG:-x1}@git": "URL: https://[hidden]@git", "URL: postgres://u:${PG:-" + planted + "}!}@db": "URL: postgres://[hidden]@db",
		"C: x --password ${PG:-" + planted + "}": "C: x --password ${PG:-[hidden]}", "C: mysql -u a -p${PG:-" + planted + "} db": "C: mysql -u a -p${PG:-[hidden]} db",
		"- DB_PASSWORD=${DB_PASSWORD:-" + planted + "}!}": "- DB_PASSWORD=[hidden]", "- DB_PASSWORD=${DB_PASSWORD:-}" + planted: "- DB_PASSWORD=[hidden]",
	} {
		if safe, found, err := HideInYAML("x:\n  " + line + "\n"); err != nil || len(found) == 0 || !strings.Contains(safe, "  "+want+"\n") {
			t.Errorf("%s: %v %v\n%s", line, found, err, safe)
		}
	}
	// An empty default is none.
	for _, line := range []string{"API_KEY: ${API_KEY:-}", "API_KEY: ${API_KEY-}", "- API_KEY=${API_KEY:-}", "# API_KEY: ${API_KEY:-}\n  a: b", "C: x --password ${API_KEY:-}", "URL: redis://:${API_KEY:-}@r",
		"URL: postgres://${POSTGRES_APPLICATION_USER:-postgres}:${API_KEY:-}@db", "C: curl http://collector.monitoring.internal:8080/ping?mail=${MAIL:-}@example.org"} {
		if text := "x:\n  " + line + "\n"; HideInFile("compose.yaml", text) != text {
			t.Errorf("%s: %s", line, HideInFile("compose.yaml", text))
		}
	}
	// Each default is named once, also in a list.
	if _, found, _ := HideInYAML("a: {DB_PASSWORD: '${DB_PASSWORD:-x1}'}\nb: ['DB_PASSWORD=${DB_PASSWORD:-x1}', 'http://${API_KEY:-x1}/${API_KEY:-x1}']\n"); !slices.Equal(found, []string{"the default of API_KEY", "the default of DB_PASSWORD"}) {
		t.Errorf("%q", found)
	}
	// So is one whose variable has a harmless name.
	if _, found, _ := HideInYAML("b: ['DB_PASSWORD=${PG:-x1}', 'x://u:${PG:-x1}@h', 'x://u:${B:-x1}@h', 'TOKEN=x1']\n"); !slices.Equal(found, []string{"b (inside the text)", "the default of B", "the default of PG"}) {
		t.Errorf("%q", found)
	}
	// What .env cannot override has the name of its place.
	for text, want := range map[string]string{"command: 'x $${DB_PASSWORD:-" + planted + "}'": "command", "URL: 'https://ghp_" + planted + ":${API_KEY:-}@git'": "URL", "CERT: \"-----BEGIN PRIVATE KEY-----\\nx1\"": "CERT", "a: [x, \"DB_PASSWORD='${PG:-x1}'!\"]": "a"} {
		if _, found, _ := HideInYAML(text + "\n"); !slices.Equal(found, []string{want + " (inside the text)"}) {
			t.Errorf("%s: %q", text, found)
		}
	}
	// An ordinary user is no token.
	for _, user := range []string{"application_user1:${PW:-}", "x-access-token-for-the-bot:${PW}", "$APPLICATION_DATABASE_USER:${PW:-}"} {
		if text := "URL: https://" + user + "@git\n"; HideInFile("compose.yaml", text) != text {
			t.Error(HideInFile("compose.yaml", text))
		}
	}
	// Scripts and messages.
	for line, want := range map[string]string{
		`export DB_PASSWORD="${DB_PASSWORD:-` + planted + `}"`: `export DB_PASSWORD="${DB_PASSWORD:-[hidden]}"`, `url = "redis://:${API_KEY:-}@r:6379/0"`: `url = "redis://:${API_KEY:-}@r:6379/0"`,
		"echo ${DB_PASSWORD:-" + planted + "} done": "echo ${DB_PASSWORD:-[hidden]} done", "echo ${DB_PASSWORD:-x}" + planted: "echo ${DB_PASSWORD:[hidden]", "echo ${API_KEY:-}\"" + planted: "echo ${API_KEY:[hidden]", "echo ${DB_PASSWORD:-p}@" + planted + "} done": "echo ${DB_PASSWORD:[hidden] done",
		"password:" + planted + "-} x": "password:[hidden] x", "echo ${DB_PASSWORD:-}" + planted + "} x": "echo ${DB_PASSWORD:[hidden] x",
		"password:-" + planted: "password:[hidden]",
	} {
		if safe := HideInText(line); safe != want {
			t.Errorf("%s: %s", line, safe)
		}
	}
}

// "$$" is a "$" for compose. Only a shell, as in a command, makes a variable of what follows.
func TestEscapedDollar(t *testing.T) {
	const pw = "$$planted7f3a"
	for text, want := range map[string]string{
		"environment: {DB_PASSWORD: " + pw + "}": `DB_PASSWORD: "[hidden]"`, "environment: [DB_PASSWORD=" + pw + "]": "DB_PASSWORD=[hidden]", "x-any: {db_password: " + pw + "}": `db_password: "[hidden]"`,
		"environment: {URL: 'postgres://u:" + pw + "@db'}": "postgres://[hidden]@db", "environment: ['URL=postgres://u:" + pw + "@db']": "postgres://[hidden]@db", "build: {args: [TOKEN=" + pw + "]}": "TOKEN=[hidden]",
		"labels: {x.password: " + pw + "}": `x.password: "[hidden]"`, "labels: [x.password=" + pw + "]": "x.password=[hidden]", "environment: {DB_PASSWORD: '$${planted7f3a}'}": `DB_PASSWORD: "[hidden]"`,
		"environment: {DB_PASSWORD: '$" + pw + "'}": `DB_PASSWORD: "[hidden]"`, "environment: {P: 'cost $$5', DB_PASSWORD: '${A}" + pw + "'}": "P: 'cost $$5'",
		"x-env: &e {URL: 'postgres://u:" + pw + "@db'}\na: {environment: *e}": "postgres://[hidden]@db", "x-env: &e [DB_PASSWORD=" + pw + "]\na: {environment: {<<: [*e]}}": "DB_PASSWORD=[hidden]",
		"labels: ['x.url=postgres://u:" + pw + "@db']": "x.url=postgres://[hidden]@db", "labels: {x.url: 'postgres://u:" + pw + "@db'}": "postgres://[hidden]@db", "driver_opts: {o: 'username=u,password=" + pw + ",vers=3'}": "username=u,password=[hidden]",
		"build: {context: 'https://u:" + pw + "@git/x'}": "https://[hidden]@git", "build: 'https://u:" + pw + "@git/x'": "https://[hidden]@git", "logging: {options: {loki-url: 'http://u:" + pw + "@loki'}}": "http://[hidden]@loki",
		"services: {test: {environment: {URL: 'postgres://u:" + pw + "@db'}}}": "postgres://[hidden]@db", "services: {command: {environment: ['URL=postgres://u:" + pw + "@db']}}": "postgres://[hidden]@db",
		"environment: {CONN: 'host=db password=" + pw + "'}": "host=db password=[hidden]", "environment: ['CONN=host=db password=" + pw + "']": "password=[hidden]", "environment: {CONN: 'Data Source=db;Password=" + pw + "'}": "Password=[hidden]",
		"environment: {CONN: 'Application Name=a b;Server=db;Password=" + pw + ";'}": "Server=db;Password=[hidden]", "environment: {CONN: \"host = db user='a b' password = " + pw + "\"}": "password = [hidden]",
		"environment: ['HOSTS=http://a:" + pw + "@b http://c']": "HOSTS=http://[hidden]@b http://c", "environment: {CONFIG: '{\"user\": \"a\", \"password\": \"" + pw + "\"}'}": `"password": "[hidden]"`, "environment: {CONFIG: \"user: a\\npassword: " + pw + "\"}": "password: [hidden]",
		"environment: {CONFIG: '[{\"name\": \"a\", \"password\": \"" + pw + "\"}]'}": `"password": "[hidden]"`, "environment: {CONFIG: '{\"a b@c\": {\"auth\": \"" + pw + "\"}}'}": `"auth": "[hidden]"`, "environment: {CONFIG: \"{\\n  \\\"password\\\": \\\"" + pw + "\\\"\\n}\"}": "[hidden]",
		"environment: {X: '$${DB_PASSWORD:-planted7f3a}'}": "$${DB_PASSWORD:-[hidden]}", "environment: ['URL=http://x/$${API_KEY:-planted7f3a}/ping']": "$${API_KEY:-[hidden]}/ping", "environment: {CONN: 'Server=db;Password=$${PG:-x planted7f3a tail}'}": "Server=db;Password=[hidden]",
		"environment: {URL: 'postgresql+asyncpg://u:" + pw + "@db a'}": "asyncpg://[hidden]@db a", "environment: {CONN: 'host=\"a b\" db-password=" + pw + "'}": "db-password=[hidden]", "environment: {CONN: \"Server=a b;\\nPassword=" + pw + ";\\nX=y\"}": "Password=[hidden]",
		"environment: {X: \"spring.user: a\\npassword: " + pw + "\"}": "password: [hidden]", "environment: ['DB_PASSWORD=$$1planted7f3a']": "DB_PASSWORD=[hidden]", "environment: {DB_PASSWORD: '$$1$$planted7f3a'}": "[hidden]", "labels: ['a-b.c/d=x://u:" + pw + "@db c']": "a-b.c/d=x://[hidden]@db c", "environment: ['DB_PASSWORD=! " + pw + "']": "DB_PASSWORD=[hidden]", "[x, 'x://u:" + pw + "@db']": "x://[hidden]@db",
		"environment: {X: '$$pw=planted7f3a'}": "$$pw=[hidden]", "environment: {X: 'key$$pat=planted7f3a'}": "key$$pat=[hidden]",
		"command: 'x $${DB_PASSWORD:-planted7f3a}'": "x $${DB_PASSWORD:-[hidden]}", "command: 'x --requirepass $${PG:-planted7f3a}'": "x --requirepass [hidden]",
		"environment: ['CONN=User ID=sa;Password=" + pw + "']": "Password=[hidden]", "environment: ['DB_PASSWORD=my " + pw + "']": "DB_PASSWORD=[hidden]", "environment: ['DB_PASSWORD=-x " + pw + "']": "DB_PASSWORD=[hidden]", "environment: {DB_PASSWORD: 'my " + pw + "'}": `DB_PASSWORD: "[hidden]"`,
		"environment: {P: '${DB_PASSWORD:-" + pw + "}'}": "${DB_PASSWORD:-[hidden]}", "command: 'run ${DB_PASSWORD:-" + pw + "}'": "run ${DB_PASSWORD:-[hidden]}",
	} {
		if safe, found, err := HideInYAML(text + "\n"); err != nil || len(found) != 1 || strings.Contains(safe, "planted") || !strings.Contains(safe, want) {
			t.Errorf("%s: %q %v\n%s", text, found, err, safe)
		}
	}
	for _, text := range []string{
		"command: sh -c 'mysqldump -p$$DB_PASSWORD db'", "command: [sh, -c, 'redis-server --requirepass $$REDIS_PASSWORD']", "entrypoint: ['--token=$$TOKEN']", "healthcheck: {test: [CMD-SHELL, 'psql postgres://u:$$POSTGRES_PASSWORD@db']}",
		"labels: [\"backup.archive-pre=sh -c 'mysqldump -p$$MYSQL_PASSWORD'\"]", "configs: {c: {content: 'export DB_PASSWORD=$$OTHER'}}", "environment: {PRICE: 5 $$, NAME: $$x, DB_PASSWORD: $OTHER}",
		// These are read by a shell also when they are one word.
		"command: ['TOKEN=$$TOKEN', --password, '$$PW']", "entrypoint: ['x://u:$$PW@db']", "healthcheck: {test: [CMD, pg_isready, -d, 'x://u:$$PW@db']}", "configs: {c: {content: 'password: $$PW'}}", "build: {dockerfile_inline: 'TOKEN=$$TOKEN'}",
		"command: 'redis-cli -a \"$${REDIS_PASSWORD:-$$REDISCLI_AUTH}\" ping'", "labels: ['r.regex=^https?://a/\\?token=(.*)$$', 'r.replacement=https://b/?token=$${12}']", "environment: {IGNORE: 'password=.*$$'}", "environment: {X: '-Dtoken=$$T', Y: '\"--token=$$T\"'}",
		"environment: [\"PRE=#!/bin/sh\\nmysqldump -p$$PW\"]", "environment: {PRE: '[ \"$$PW\" ] && mysqldump -p$$PW db'}",
		// An image may run a variable as a command.
		"environment: {PRE: 'mysqldump -p$$MYSQL_PASSWORD db'}", "environment: ['PRE=mysqldump -p$$MYSQL_PASSWORD db']", "environment: {PRE: \"docker exec db sh -c 'redis-cli --pass $$REDIS_PASSWORD; x --token=$$TOKEN'\"}",
		"environment: {ARGS: '--requirepass $$REDIS_PASSWORD'}", "environment: ['ARGS=--password=$$DB_PASSWORD']", "environment: {PRE: 'pg_dump postgres://u:$$PGPASSWORD@db'}", "environment: {PRE: \"#!/bin/sh\\nmysqldump -p$$PW\"}",
		"environment: {PRE: 'curl -H \"Authorization: Bearer $$TOKEN\" http://x'}", "labels: {ofelia.job-exec.x.command: 'pg_dump postgres://u:$$PGPASSWORD@db'}", "x-check: &c {test: [CMD, x, '--token=$$TOKEN']}\na: {healthcheck: *c}",
		"environment: {CRONTAB: '*/15 * * * * mysqldump -h db -p$$MYSQL_PASSWORD app > /b.sql'}", "environment: {CRONTAB: \"*/5 * * * * x\\n0 3 * * * pg_dump postgres://u:$$PW@db/x\"}", "environment: {CRON: '@daily mysqldump -p$$PW app'}",
		"environment: {PRE: \"# dump the database first\\ndocker exec db sh -c 'mysqldump -u root -p$$PW'\"}", "environment: ['PRE=[ -n \"$$PW\" ] && mysqldump -p$$PW db']", "environment: {PRE: '(mysqldump -p$$PW db | gzip) > /x'}",
		"environment: {PRE: 'date; mysqldump -p$$PW db'}", "environment: {PRE: '$$HOME/backup.sh --password=$$PW'}", "environment: {PRE: 'TZ=UTC mysqldump -p$$PW db'}", "environment: ['PRE=TZ=UTC mysqldump -p$$PW db']", "environment: {PRE: 'export A=1; x --token=$$TOKEN'}",
		"labels: ['cron.backup.job=*/30 * * * * redis-cli --pass $$REDIS_PASSWORD save']", "labels: ['r.replacement=https://b.example.com/invite?token=$${1}']", "labels: {r.replacement: 'https://$${1}:$$2@b/'}",
		"build: {dockerfile_inline: \"# syntax=docker/dockerfile:1.7\\nFROM node:20\\nENV NPM_TOKEN=$$NPM_TOKEN\"}", "environment: {LOG_FORMAT: '$$remote_addr - [$$time_local] token=$$http_token'}",
		"command: [sh, -c, 'redis-server --requirepass \"$${REDIS_PASSWORD:-}\" --save 60 1']", "x-pre: &p '*/5 * * * * mysqldump -p$$PW'\na: {environment: {PRE: *p}, labels: [*p]}",
		"post_start: [{command: ['x', '--token=$$TOKEN']}]", "labels: ['t.replacement=https://$${1}/x', 't.regex=^https?://(.*)$$']",
	} {
		if safe, found, err := HideInYAML(text + "\n"); err != nil || len(found) > 0 {
			t.Errorf("%s: %q %v\n%s", text, found, err, safe)
		}
	}
}

// A line that is commented out is read as what it was; a commented command keeps its variables.
func TestEscapedDollarInAComment(t *testing.T) {
	for line, want := range map[string]string{
		"# DB_PASSWORD: $$planted7f3a": "# DB_PASSWORD: [hidden]", "# - DB_PASSWORD=$$planted7f3a": "# - DB_PASSWORD=[hidden]", `# DB_PASSWORD: "$$planted7f3a"`: `# DB_PASSWORD: [hidden]`,
		"# URL: postgres://u:$$planted7f3a@db": "# URL: postgres://[hidden]@db", "# DB_PASSWORD: ${PG:-$$planted7f3a}": "# DB_PASSWORD: ${PG:-[hidden]}",
		"# postgres://u:$$planted7f3a@db": "# postgres://[hidden]@db", "c: d # postgres://u:$$planted7f3a@db": "c: d # postgres://[hidden]@db",
	} {
		if safe := HideInFile("compose.yaml", "a:\n  "+line+"\n  b: c # x\n"); !strings.Contains(safe, "  "+want+"\n") {
			t.Errorf("%s:\n%s", line, safe)
		}
	}
	for _, line := range []string{"# command: mysqldump -p$$DB_PASSWORD db", "# command: ['--token=$$TOKEN']", "# test: [CMD-SHELL, 'psql postgres://u:$$PW@db']", "# - PRE=mysqldump -p$$PW db", `# PRE: "mysqldump -p$$PW db"`,
		"# pg_dump postgres://u:$$PW@db", "# - --token=$$TOKEN", "# export TOKEN=$$OTHER", `# PRE: "*/5 * * * * mysqldump -p$$PW"`, "# TZ=UTC mysqldump -p$$PW db", `# "command": "mysqldump -p$$PW"`, `#     ["CMD-SHELL", "mysqladmin ping -u root -p$$PW"]`, "# t.regex=token=(.*)$$", "# DB_PASSWORD: $OTHER"} {
		if text := "a:\n  " + line + "\n  b: c\n"; HideInFile("compose.yaml", text) != text {
			t.Errorf("%s:\n%s", line, HideInFile("compose.yaml", text))
		}
	}
}

// Files HideInYAML refuses or cannot parse, with values that go on below their name.
func TestSecretsBelowTheirName(t *testing.T) {
	compose := "services:\n  a:\n    image: x:7878\n    environment:\n      DB_PASSWORD: |\n        " + planted + "\n    command:\n      - --password\n      - " + planted + "\n"
	for name, text := range map[string]string{
		"compose.yaml": compose + "---\nx: 1\n", "broken.yaml": compose + "x: {{ .Values.x }}: y\n", "list.yml": "port: 7878\ntokens:\n- " + planted + "\n- " + planted + "\nx: }\n",
		"a.toml": "tokens = [\n  \"" + planted + "\",\n]\nport = 7878\n", "b.json": "{\n  // mine\n  \"password\":\n    \"" + planted + "\",\n  \"port\": 7878,,\n}",
	} {
		if safe := HideInFile(name, text); strings.Contains(safe, planted) || !strings.Contains(safe, "7878") {
			t.Errorf("%s:\n%s", name, safe)
		}
	}
	if safe := HideInFile("two.yaml", "a: 1\n---\nb: 2\n"); safe != "a: 1\n---\nb: 2\n" {
		t.Errorf("%q", safe)
	}
}

func TestAgentCannotSetASecret(t *testing.T) {
	for name, value := range map[string]string{"DB_PASSWORD": "$" + planted, "API_KEY": "${" + planted + "}", "DATABASE_URL": "postgres://app:$" + planted + "@db/app", "OPTS": "--password $" + planted} {
		if text, err := newEnv(map[string]string{name: value}); err == nil || strings.Contains(err.Error(), planted) {
			t.Errorf("%s: %q %v", name, text, err)
		}
	}
	for name, value := range map[string]string{"ENABLE_AUTH": "true", "DB_PASSWORD": "", "PRICE": "5 $ or $x", "DATABASE_URL": "postgres://app:CHANGE_ME@db/app"} {
		if text, err := newEnv(map[string]string{name: value}); err != nil || text != name+"='"+value+"'\n" {
			t.Errorf("%s: %q %v", name, text, err)
		}
	}
	text := "DB_PASSWORD=" + planted + "\nENABLE_AUTH=true\n"
	for _, value := range []string{"", "true", "null"} {
		if edit, err := SetEnv(text, map[string]string{"DB_PASSWORD": value}, nil); err == nil {
			t.Errorf("%q replaces a password: %q", value, edit.Text)
		}
	}
	edit, err := SetEnv(text, map[string]string{"ENABLE_AUTH": "false"}, nil)
	if err != nil || !slices.Equal(edit.Changes, []string{".env: ENABLE_AUTH = false (was true)"}) {
		t.Errorf("%v %q", err, edit.Changes)
	}
}

func TestPlaceholderInAnyForm(t *testing.T) {
	for value, want := range map[string]int{"CHANGE_ME": 1, "change_me": 1, "Change_Me": 1, "CHANGE_ME_IN_ARCANE": 1, "postgres://a:change_me@db": 1, "EXCHANGE_METHOD": 0, "exchange_method": 0, "CHANGE_MESSAGE": 0} {
		if report := check(t, "services: {a: {image: x}}", map[string]string{"A": value}); len(report.Waiting) != want {
			t.Errorf(".env %s: %v", value, report.Waiting)
		}
		if report := check(t, "services: {a: {image: x, environment: {A: '"+value+"'}}}", nil); len(report.Waiting) != want {
			t.Errorf("compose %s: %v", value, report.Waiting)
		}
	}
}

// A secret is hidden before its line is shortened: half of it would not be recognized.
func TestLongWarningsHideSecretsFirst(t *testing.T) {
	env := map[string]string{"API_KEY": planted}
	for pad := range 40 {
		report := check(t, "services: {w: {image: x}}\nvolumes: {v: {driver_opts: {o: 'lowerdir=/"+strings.Repeat("a", 80+pad)+",x=${API_KEY},password="+planted+"'}}}", env)
		if all := strings.Join(report.Warnings, "\n"); strings.Contains(all, planted[:4]) || len(report.Warnings) != 1 {
			t.Fatalf("%d: %s", pad, all)
		}
	}
}

func TestHomeFolder(t *testing.T) {
	for source, want := range map[string]string{"~/.ssh": "mounts the host path ~/.ssh.", "~": "mounts the host path ~.", "~/app": ""} {
		report := check(t, "services: {a: {image: x, volumes: ['"+source+":/x']}}", nil)
		if all := strings.Join(report.Warnings, "\n"); want == "" && all != "" || !strings.Contains(all, want) {
			t.Errorf("%s: %q", source, all)
		}
	}
}

// Too many lines to compare are shown all the same.
func TestDiffOfHugeFiles(t *testing.T) {
	before, after := strings.Repeat("a: 1\n", 2100), strings.Repeat("b: 1\n", 2100)
	if got := Diff(before, after); len(got) != 4200 || got[0] != "- a: 1" || got[4199] != "+ b: 1" {
		t.Error(len(got))
	}
}

func TestWaiting(t *testing.T) {
	set := map[string]string{"DB_PASSWORD": "x"}
	for value, want := range map[string]bool{
		"CHANGE_ME": true, "${DB_PASSWORD:-CHANGE_ME}": false, "${OTHER:-CHANGE_ME}": true, "${DB_PASSWORD:?replace CHANGE_ME}": false, "${OTHER:?replace CHANGE_ME}": false, "${DB_PASSWORD} CHANGE_ME": true,
	} {
		// Compose itself refuses a missing variable, so only the list counts.
		report, _ := Check(t.Context(), "demo", []string{"services: {a: {image: x, environment: {P: '" + value + "'}}}"}, set, nil)
		if (len(report.Waiting) > 0) != want {
			t.Errorf("%s: %v", value, report.Waiting)
		}
	}
	// A variable whose default waits is named, once.
	inFile := "a CHANGE_ME written in the compose file"
	for text, want := range map[string][]string{
		"P: '${KEY:-\"CHANGE_ME\"}', Q: '${KEY-CHANGE_ME}'": {"KEY"}, "P: '${EMPTY:-CHANGE_ME}'": {"EMPTY"}, "P: 'x://u:${KEY:-change_me}@${B:-CHANGE_ME}'": {"B", "KEY"},
		"P: '${KEY:-CHANGE_ME}', Q: CHANGE_ME": {"KEY", inFile}, "P: CHANGE_ME, Q: CHANGE_ME": {inFile}, "P: '${A:-${B:-CHANGE_ME}}'": {"B"}, "P: '${KEY:+CHANGE_ME}'": {inFile},
	} {
		file := "services: {a: {image: x, environment: {" + text + "}}}"
		if report, _ := Check(t.Context(), "demo", []string{file, file}, map[string]string{"EMPTY": ""}, nil); !slices.Equal(report.Waiting, want) {
			t.Errorf("%s: %q", text, report.Waiting)
		}
	}
	// A comment does not wait, a further document does.
	for text, want := range map[string]int{"# CHANGE_ME\nservices: {}\n---\nx: 1\n": 0, "services: {}\n---\nx: CHANGE_ME\n": 1} {
		if report, err := Check(t.Context(), "demo", []string{text}, nil, nil); err == nil || len(report.Waiting) != want {
			t.Errorf("%q: %v %v", text, report.Waiting, err)
		}
	}
}

func TestReferencesInEnv(t *testing.T) {
	text := "A=1\nB=${A}\nDB_PASSWORD=${GLOBAL}\nC=x${GLOBAL}\n"
	if env, ok := Env(text, nil); !ok || env["B"] != "1" || env["DB_PASSWORD"] != "${GLOBAL}" || env["C"] != "x${GLOBAL}" {
		t.Error(env)
	}
	if env, ok := Env(text, map[string]string{"GLOBAL": "g", "A": "2"}); !ok || env["B"] != "2" || env["DB_PASSWORD"] != "g" || env["C"] != "xg" {
		t.Error(env)
	}
	if env, ok := Env(text, map[string]string{}); !ok || env["DB_PASSWORD"] != "" {
		t.Error(env)
	}
	if edit, err := SetEnv(text, map[string]string{"DB_PASSWORD": "true"}, nil); err == nil {
		t.Errorf("a password that refers to another variable was replaced: %q", edit.Text)
	}
	if edit, err := SetEnv(text, map[string]string{"DB_PASSWORD": Placeholder, "C": "y"}, nil); err != nil || !slices.Equal(edit.Kept, []string{"DB_PASSWORD"}) || !slices.Equal(edit.Changes, []string{".env: C = y (was x[hidden])"}) {
		t.Errorf("%v %q", err, edit)
	}
}

func TestVolumeOptionsAreShownInFull(t *testing.T) {
	report := check(t, "services: {a: {image: x}}\nvolumes: {v: {driver_opts: {type: overlay, device: overlay, o: 'lowerdir=/srv/"+strings.Repeat("a", 200)+",password="+planted+",upperdir=/etc'}}}\n", nil)
	if all := strings.Join(report.Warnings, "\n"); !strings.Contains(all, "upperdir=/etc") && !strings.Contains(all, Hidden) || strings.Contains(all, planted) {
		t.Error(all)
	}
}
