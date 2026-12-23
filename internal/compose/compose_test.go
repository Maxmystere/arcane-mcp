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
