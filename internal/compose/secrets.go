// Package compose finds what a person should know about a compose file before it runs, and hides its secrets.
package compose

import (
	"cmp"
	"errors"
	"fmt"
	"io"
	"maps"
	"path"
	"regexp"
	"slices"
	"strings"
	"unicode"

	"go.yaml.in/yaml/v3"
)

const (
	// Hidden replaces a secret in everything the model reads.
	Hidden = "[hidden]"
	// Placeholder is what an agent writes for a secret; a person replaces it in Arcane.
	Placeholder = "CHANGE_ME"
	// InComment is the name HideInYAML gives when only a comment looks like it holds a secret.
	InComment = "a comment"
)

var (
	secretWord = words("pass pwd pw key keys auth dsn cookie pat creds jwt")
	// AUTH_URL, TOKEN_TTL or PASSWORD_FILE are about a secret and do not hold one. A login inside a URL is found anyway.
	aboutSecret = words("file path dir url uri host port user username name enabled length ttl expiry expiration timeout method mode type algorithm issuer in days hours minutes seconds size limit")
	// DBPASS and MASTERKEY are written as one word.
	endsSecret   = regexp.MustCompile(`(key|pass)$`)
	endsHarmless = regexp.MustCompile(`(monkey|donkey|turkey|hotkey|whiskey|compass|bypass|overpass|keepass)$`)
	secretPart   = regexp.MustCompile(`password|passwd|passphrase|requirepass|masterauth|secret|token|apikey|credential|privatekey|authorization`)
	basicAuth    = regexp.MustCompile(`(basicauth|digestauth)\.users$`)

	reference = regexp.MustCompile(`\$\{[^{}]*\}`)
	referred  = regexp.MustCompile(`^\$\{(\w+)(.*)\}$`)
	fallback  = regexp.MustCompile(`(\$+\{(\w+):?-)([^{}]+)\}`)
	variable  = regexp.MustCompile(`\$\$?(\w+|\{\w+(:?\?[^{}]*|:?-(\[hidden\])?)?\})`) // no default value but an empty or hidden one: it would be a secret itself
	defaulted = regexp.MustCompile(`^(\$\{(\w+):?-)[^{}]+\}$`)
	settled   = regexp.MustCompile(`\$\{(\w+):?-(\[hidden\])?\}`)                                       // a default that is empty or already hidden
	settledIn = regexp.MustCompile(`^-(\[hidden\])?\}(?:[@/](?:[^\s{}]|\$\{[^{}]*\})*|["')]*)(?:\s|$)`) // the end of one, after a colon
	aDefault  = regexp.MustCompile(`\$\{(\w+):?-([^}]+)`)
	nameOf    = regexp.MustCompile(`\$\{?\w+`)
	longWord  = regexp.MustCompile(`[^{}:]{20}`)
	scheme    = regexp.MustCompile(`^(?i)(bearer|basic|digest|token)\s+`)

	pemBlock   = regexp.MustCompile(`(?s)-----BEGIN [A-Z0-9 ]+-----.*?(-----END [A-Z0-9 ]+-----|\z)`)
	urlLogin   = regexp.MustCompile(`([A-Za-z][A-Za-z0-9+.-]*://)([^/\s@"':]*)(:[^\s"']*)?@`)
	urlPort    = regexp.MustCompile(`^:\d{1,5}[/?]`)
	assignment = regexp.MustCompile(`^(\s*(?:[#;-]\s*|export\s+)*["']?([\w.-]+)["']?\s*(?:=|:\s)\s*)(\S.*)$`)

	// Group 1 is the name and group 2 the value.
	anyValue = `\[hidden\]|\\+"[^"]*"|"(?:[^"\\]|\\.)*"?|'[^']*'?|(?i:bearer|basic|digest|token)\s+\S+|[^\s"']\S*`
	xmlPair  = regexp.MustCompile(`<([\w.-]+)>([^<]+)</`)
	xmlEntry = regexp.MustCompile(`(?i:key|name)=["']([\w.-]+)["']\s+value=("[^"]*"|'[^']*')`)
	pair     = regexp.MustCompile(`([\w.-]+)(?:\\*["']?\s*=\s*|\\*["']\s*[:,]\s*|\s*:\s+)(` + anyValue + `)`)
	flag     = regexp.MustCompile(`(?:^|\s)(--?[A-Za-z][\w-]*|requirepass|masterauth)\s+(` + anyValue + `)`)
	// In a message "password:x" is a password; in a compose file "secrets:/run/x" is a volume and "my-token:1.2" an image.
	tightPair = regexp.MustCompile(`(?i)([\w.-]*(?:password|passwd|pwd|secret|token|api_?key)):([^\s/]\S*)`)
	// These hold a secret whatever the name.
	command = regexp.MustCompile(`((?:mysql|mariadb)\S*\s(?:.*\s)?-p|curl\s(?:.*\s)?(?:-u|--user)[\s=]*["']?[^\s:]+:)([^\s"']+)`)
	hookURL = regexp.MustCompile(`(https://(?:(?:\w+\.)?discord(?:app)?\.com/api/webhooks/[^\s"'/]+/|hooks\.slack\.com/\w+/[^\s"'/]+/[^\s"'/]+/|api\.telegram\.org/bot))([^\s"'/]+)`)
)

// placeholder finds CHANGE_ME in any case and in "CHANGE_ME_IN_ARCANE", but not in "EXCHANGE_METHOD".
var placeholder = regexp.MustCompile(`(?i)(?:^|[^a-z])` + Placeholder + `(?:[^a-z]|$)`)

// waiting returns what still has to be set in a text with the placeholder: the variables that have it as their default
// value, and "a CHANGE_ME …" for any other. A reference does not wait once its variable is set, nor does its error
// message, as in ${DB_PASSWORD:?replace CHANGE_ME}.
func waiting(text string, known map[string]string) (names []string) {
	rest := reference.ReplaceAllStringFunc(text, func(match string) string {
		m := referred.FindStringSubmatch(match)
		if m == nil {
			return match
		}
		kind := strings.TrimPrefix(m[2], ":")
		if known[m[1]] != "" || strings.HasPrefix(kind, "?") {
			return ""
		}
		if strings.HasPrefix(kind, "-") && placeholder.MatchString(kind) {
			names = append(names, m[1])
			return ""
		}
		return match
	})
	if placeholder.MatchString(rest) {
		names = append(names, "a "+Placeholder+" written in the compose file")
	}
	return names
}

func words(list string) map[string]bool {
	set := map[string]bool{}
	for _, word := range strings.Fields(list) {
		set[word] = true
	}
	return set
}

// SecretName reports whether a variable, key, label or flag of this name holds a secret.
func SecretName(name string) bool {
	if basicAuth.MatchString(strings.ToLower(name)) {
		return true
	}
	name = strings.TrimLeft(name[strings.LastIndex(name, ".")+1:], "-") // a label's middle parts are names someone chose
	var words []string
	last := rune(0)
	for _, r := range name {
		switch {
		case !unicode.IsLetter(r) && !unicode.IsDigit(r):
			words = append(words, "")
		case len(words) == 0 || unicode.IsUpper(r) && unicode.IsLower(last):
			words = append(words, string(unicode.ToLower(r)))
		default:
			words[len(words)-1] += string(unicode.ToLower(r))
		}
		last = r
	}
	if len(words) > 1 && aboutSecret[words[len(words)-1]] {
		return false
	}
	for _, word := range words {
		if secretWord[word] || endsSecret.MatchString(word) && !endsHarmless.MatchString(word) {
			return true
		}
	}
	return secretPart.MatchString(strings.Join(words, ""))
}

// literal reports whether a value under a secret's name is the secret itself and not a reference to it.
func literal(value string) bool {
	value = strings.TrimRight(strings.Trim(strings.TrimSpace(value), `\"'`), `,;)"'`)
	rest := variable.ReplaceAllString(scheme.ReplaceAllString(value, ""), "")
	if settled.MatchString(value) && strings.Trim(rest, " :,") != "" {
		return true // what follows may be the end of a default with a brace in it
	}
	return !harmless(value) && strings.IndexFunc(rest, func(r rune) bool { return unicode.IsLetter(r) || unicode.IsDigit(r) }) >= 0
}

func harmless(value string) bool {
	switch strings.ToLower(value) {
	case "", "true", "false", "null", strings.ToLower(Placeholder), Hidden:
		return true
	}
	return false
}

const (
	defaultOf = "the default of "
	// dollar stands for "$$" where it is a "$" and what follows no variable. The letter makes it count as text, and is
	// none that a name may have.
	dollar = "\uE0FEª"
)

// A shell makes a variable of "$$NAME". It may read these parts of a compose file, and any value that is a command, as
// some images run one from a variable or a label: "mysqldump -p$$DB_PASSWORD".
var (
	shellKeys = words("command entrypoint test content dockerfile_inline")
	aFlag     = regexp.MustCompile(`^\s*["']?--?[A-Za-z]`)
	// Other texts with spaces are commands, except URLs, "name: value", JSON, "host=db password=x" and "Data Source=db;Password=x".
	data = regexp.MustCompile(`^\s*["']?(?:\S*\s*$|[A-Za-z][\w+.:-]*://|[\w.-]+["']?:\s|(?:\[\s*)?\{\s*"[^"]*"\s*:|(?:[\w.-]+\s*=\s*(?:"[^"]*"|'[^']*'|\S+)\s*)+$|(?:[\w ]+=[^;]*;\s*)+(?:[\w ]+=[^;]*)?$)`)
	// entry is "NAME=value" in a list, or that or "name: value" in a comment.
	entry = regexp.MustCompile(`(?s)^[\s#]*(?:-\s+)?(?:["']?(\w[\w./-]*)["']?\s*(?:=|:\s)\s*)?(.*)$`)
	// Not before a name, "$$" has no meaning of its own: "^/(.*)$$", "https://$${1}". A default is searched as it is.
	dollars = regexp.MustCompile(`((?:\$\$)+)(?:(\{\d+\}|\d\b|\{\w+:?-)|([\w{$]))?`)
)

func isCommand(value string) bool { return aFlag.MatchString(value) || !data.MatchString(value) }

func isCommandEntry(text string) bool {
	m := entry.FindStringSubmatch(text)
	return shellKeys[m[1]] || !SecretName(m[1]) && isCommand(m[2])
}

func escaped(text string) string {
	out, done := "", 0
	for _, m := range dollars.FindAllStringSubmatchIndex(text, -1) {
		if m[4] < 0 && m[6] >= 0 {
			out += text[done:m[0]] + strings.Repeat(dollar, (m[3]-m[2])/2)
			done = m[3]
		}
	}
	return out + text[done:]
}

func hideInText(text string) string {
	text, _ = findInText(text)
	return text
}

// findInText hides secrets in one string of a file: URL logins, NAME=value, --flag value, name: value, private keys,
// and default values. For each it returns "the default of NAME", or "" when it was no default.
func findInText(text string) (safe string, found []string) {
	if safe = pemBlock.ReplaceAllString(text, Hidden); safe != text {
		found = append(found, "")
	}
	safe = fallback.ReplaceAllStringFunc(safe, func(match string) string {
		m := fallback.FindStringSubmatch(match)
		value, what := escaped(m[3]), defaultOf+m[2]
		if strings.HasPrefix(m[1], "$$") { // the shell's default, which .env does not change
			value, what = m[3], ""
		}
		if !SecretName(m[2]) || !literal(value) {
			return match
		}
		found = append(found, what)
		return m[1] + Hidden + "}"
	})
	lines := strings.Split(safe, "\n")
	for i, line := range lines {
		// "${NAME:?Set the password: ...}" is one word and not a text to search.
		var references []string
		keep := func(match string) string {
			references = append(references, match)
			return "\x00" + string(rune(0xE000+len(references)-1))
		}
		restore := func(text string) string {
			for i, original := range references {
				text = strings.ReplaceAll(text, "\x00"+string(rune(0xE000+i)), original)
			}
			return text
		}
		secret := func(_, value string) bool { return literal(restore(value)) }
		named := func(name, value string) bool { return SecretName(name) && secret(name, value) }
		cover := func(value string) string { // of ${NAME:-value} only the value
			if m := defaulted.FindStringSubmatch(strings.Trim(restore(value), `\"'`)); m != nil {
				found = append(found, defaultOf+m[2])
				return keep(m[1] + Hidden + "}")
			}
			found = append(found, "")
			return Hidden
		}

		line = reference.ReplaceAllStringFunc(line, keep)
		line = urlLogin.ReplaceAllStringFunc(line, func(match string) string {
			m := urlLogin.FindStringSubmatch(match)
			if m[3] == "" && secret("", m[2]) {
				return m[1] + cover(m[2]) + "@"
			} else if m[3] == "" || urlPort.MatchString(m[3]) {
				return match
			}
			password := m[3][1:]
			if secret("", password) {
				if password = cover(password); password == Hidden {
					return m[1] + Hidden + "@"
				}
			}
			// Beside a password that may be empty, a long user is a token.
			if settled.MatchString(restore(password)) && longWord.MatchString(nameOf.ReplaceAllString(restore(m[2]), "")) {
				return m[1] + cover("") + "@"
			}
			return m[1] + m[2] + ":" + password + "@"
		})
		for _, pattern := range []*regexp.Regexp{hookURL, command} {
			line = hide(line, pattern, secret, cover)
		}
		for _, pattern := range []*regexp.Regexp{xmlPair, xmlEntry} {
			line = hide(line, pattern, named, cover)
		}
		if m := assignment.FindStringSubmatch(line); m != nil && named(m[2], m[3]) {
			value := cover(m[3])
			if value != Hidden {
				value = quote(m[3]) + value + quote(m[3])
			}
			line = m[1] + value
		}
		lines[i] = restore(hide(hide(line, pair, named, cover), flag, named, cover))
	}
	return strings.Join(lines, "\n"), found
}

// hide covers the values a pattern finds, where is says so. After a harmless name the search goes on inside its value.
func hide(line string, pattern *regexp.Regexp, is func(name, value string) bool, cover func(value string) string) string {
	var out strings.Builder
	for {
		m := pattern.FindStringSubmatchIndex(line)
		if m == nil {
			return out.String() + line
		}
		next := m[3]
		if value := line[m[4]:m[5]]; is(line[m[2]:m[3]], value) {
			out.WriteString(line[:m[4]] + quote(value) + cover(value) + quote(value))
			next = m[5]
		} else {
			out.WriteString(line[:next])
		}
		line = line[next:]
	}
}

// quote returns the quotes a value starts with.
func quote(value string) string { return value[:len(value)-len(strings.TrimLeft(value, `\"'`))] }

// hideKnown hides the values of secret variables wherever a text quotes them, the longest first.
// The marked ones are secret whatever their name.
func hideKnown(text string, env map[string]string, marked ...string) string {
	var known []string
	for name, value := range env {
		if !SecretName(name) && !slices.Contains(marked, name) {
			m := urlLogin.FindStringSubmatch(value)
			if m == nil || m[3] == "" || urlPort.MatchString(m[3]) {
				continue
			}
			value = m[3][1:]
		}
		if len(value) >= 4 && !harmless(value) { // shorter ones would hide half of the text
			known = append(known, value)
		}
	}
	slices.SortFunc(known, func(a, b string) int { return cmp.Or(len(b)-len(a), strings.Compare(a, b)) })
	for _, value := range known {
		text = strings.ReplaceAll(text, value, Hidden)
	}
	return text
}

// HideValues hides the values of secret variables and whatever else looks like a secret.
func HideValues(text string, env map[string]string, marked ...string) string {
	return hideInText(hideKnown(text, env, marked...))
}

// misread is how compose's errors quote what they could not read of a .env or compose file, which may be a secret.
var misread = regexp.MustCompile(`(?s)((?:in variable name|unterminated quoted value|Invalid template:|escape any \$ with another \$\.)\s+)\S.*`)

// HideInText hides secrets in a message or a file without a known structure.
func HideInText(text string) string {
	return hide(hideInText(misread.ReplaceAllString(text, "${1}"+Hidden)), tightPair,
		func(_, value string) bool { return !settledIn.MatchString(value) && literal(value) }, func(string) string { return Hidden })
}

// hideInNode hides the secrets of a YAML tree in place and returns the names they stood under.
// shell tells that a shell may read it, which makes a variable of "$$NAME".
func hideInNode(node *yaml.Node, name string, shell bool) (found []string) {
	hide := func(n *yaml.Node, under string) {
		if m := defaulted.FindStringSubmatch(n.Value); m != nil {
			n.Value = m[1] + Hidden + "}"
			found = append(found, defaultOf+m[2])
			return
		}
		n.Value, n.Tag, n.Style = Hidden, "!!str", yaml.DoubleQuotedStyle
		found = append(found, under)
	}
	hideInComments(node)
	switch node.Kind {
	case yaml.ScalarNode:
		text := escaped(node.Value)
		if SecretName(name) && literal(text) {
			hide(node, name)
			break
		}
		if shell {
			text = node.Value
		}
		safe, hidden := findInText(text)
		for _, what := range hidden {
			found = append(found, cmp.Or(what, strings.TrimSpace(name+" (inside the text)")))
		}
		node.Value = strings.ReplaceAll(safe, dollar, "$$")
	case yaml.MappingNode:
		for i := 0; i+1 < len(node.Content); i += 2 {
			key, value := node.Content[i].Value, node.Content[i+1]
			hideInComments(node.Content[i])
			found = append(found, hideInNode(value, key, shellKeys[key] || isCommand(scalar(value)))...)
		}
	case yaml.SequenceNode:
		for i, item := range node.Content {
			if i > 0 && item.Kind == yaml.ScalarNode && strings.HasPrefix(node.Content[i-1].Value, "-") &&
				!strings.Contains(node.Content[i-1].Value, "=") && SecretName(node.Content[i-1].Value) && literal(item.Value) {
				hide(item, node.Content[i-1].Value)
				continue
			}
			inherited := ""
			if name != "secrets" && item.Kind == yaml.ScalarNode {
				inherited = name // tokens: [a, b]; but "secrets:" lists names
			}
			found = append(found, hideInNode(item, inherited, shell || isCommandEntry(scalar(item)))...)
		}
	case yaml.AliasNode: // DB_PASSWORD: *pw
		if node.Alias.Kind == yaml.ScalarNode {
			found = hideInNode(node.Alias, name, shell)
		}
	case yaml.DocumentNode:
		for _, item := range node.Content {
			found = append(found, hideInNode(item, "", false)...)
		}
	}
	return found
}

// scalar returns the text of a node, or of what it is an alias for.
func scalar(node *yaml.Node) string {
	if node.Kind == yaml.AliasNode {
		return node.Alias.Value
	}
	return node.Value
}

func hideInComments(node *yaml.Node) {
	for _, comment := range []*string{&node.HeadComment, &node.LineComment, &node.FootComment} {
		lines := strings.Split(*comment, "\n")
		for i, line := range lines {
			if !isCommandEntry(line) {
				line = escaped(line)
			}
			// "# password: ask the user" is a sentence, "# password: x7f3a" is not.
			if m := assignment.FindStringSubmatch(line); m != nil && strings.Contains(strings.TrimSpace(m[3]), " ") && !strings.ContainsAny(m[3], `"'`) {
				lines[i] = m[1] + hideInText(m[3])
			} else {
				lines[i] = hideInText(line)
			}
		}
		*comment = strings.ReplaceAll(strings.Join(lines, "\n"), dollar, "$$")
	}
}

// belowSecret starts a value that may go on in the lines below: "password: |", "tokens = [", "- --password".
var belowSecret = regexp.MustCompile(`^\s*(?:- +)?["']?([\w.-]+)["']?(?:\s*[:=].*|,?\s*)$`)

// hideBelow hides what goes on in the lines below a secret's name. Only a file that cannot be parsed needs it.
func hideBelow(text string) string {
	indent := func(line string) int { return len(line) - len(strings.TrimLeft(line, " \t")) }
	lines, secret, list, flag := strings.Split(text, "\n"), -1, false, false
	for i, line := range lines {
		bare := strings.TrimSpace(line)
		if bare == "" {
			continue
		}
		item := strings.HasPrefix(bare, "- ")
		if secret >= 0 && (indent(line) > secret || list && item && indent(line) == secret) || flag && literal(strings.TrimPrefix(bare, "- ")) {
			lines[i], flag = line[:indent(line)]+Hidden, false
			continue
		}
		secret, flag = -1, false
		if m := belowSecret.FindStringSubmatch(line); m != nil && SecretName(m[1]) {
			if strings.ContainsAny(bare, ":=") {
				secret, list = indent(line), !item // a list may stand as far left as its key
			} else {
				flag = strings.HasPrefix(m[1], "-")
			}
		}
	}
	return strings.Join(lines, "\n")
}

// documents reads every YAML document of a file, up to the first error.
func documents(text string) (all []map[string]any) {
	for file := yaml.NewDecoder(strings.NewReader(text)); ; {
		var doc map[string]any
		if file.Decode(&doc) != nil {
			return all
		}
		all = append(all, doc)
	}
}

// parse reads a file with one YAML document. Compose merges further ones, which nobody here would look at.
func parse(text string, into any) error {
	file := yaml.NewDecoder(strings.NewReader(text))
	if err := file.Decode(into); err != nil && err != io.EOF {
		return err
	}
	if file.Decode(new(yaml.Node)) != io.EOF {
		return errors.New("it holds more than one YAML document (---)")
	}
	return nil
}

// HideInYAML returns the text without its secrets, and the names of what was hidden. Without secrets the text is untouched.
func HideInYAML(text string) (string, []string, error) {
	var doc yaml.Node
	if err := parse(text, &doc); err != nil {
		return "", nil, err
	}
	before, err := yaml.Marshal(&doc)
	if err != nil {
		return "", nil, err
	}
	found := hideInNode(&doc, "", false)
	after, err := yaml.Marshal(&doc)
	if err != nil || string(before) == string(after) {
		return text, nil, err
	}
	if len(found) == 0 {
		found = []string{InComment}
	}
	slices.Sort(found)
	return string(after), slices.Compact(found), nil
}

// Emptied returns the variables that had a secret as their default value, have none any more, and are not set.
// One that has no default and is missing in .env is a warning of Check.
func (r Report) Emptied(before, after string) (names []string) {
	_, had, _ := HideInYAML(before)
	live := func(text string) string { // without comments and the variables of a shell
		return strings.ReplaceAll(fmt.Sprint(documents(text)), "$$", "")
	}
	before, after = live(before), live(after)
	defaults := func(text string) map[string]bool {
		names := map[string]bool{}
		for _, m := range aDefault.FindAllStringSubmatch(text, -1) {
			names[m[1]] = names[m[1]] || literal(m[2])
		}
		return names
	}
	kept := defaults(after)
	for name, secret := range defaults(before) {
		value, set := r.known[name]
		if !secret || kept[name] || value != "" || !SecretName(name) && !slices.Contains(had, defaultOf+name) {
			continue
		}
		empty := `\$\{` + name + `:?-\}`
		if set {
			empty += `|\$` + name + `\b|\$\{` + name + `[}?]`
		}
		if regexp.MustCompile(empty).MatchString(after) {
			names = append(names, name)
		}
	}
	slices.Sort(names)
	return names
}

// hideInDocuments is HideInYAML for a file that may hold several documents.
func hideInDocuments(text string) (string, error) {
	var all []string
	for file := yaml.NewDecoder(strings.NewReader(text)); ; {
		var doc yaml.Node
		if err := file.Decode(&doc); err == io.EOF {
			break
		} else if err != nil {
			return "", err
		}
		hideInNode(&doc, "", false)
		safe, err := yaml.Marshal(&doc)
		if err != nil {
			return "", err
		}
		all = append(all, string(safe))
	}
	return strings.Join(all, "---\n"), nil
}

// isEnv tells whether a file is shown as a list of variables, without its comments.
func isEnv(name string) bool {
	return path.Ext(name) == ".env" || strings.HasPrefix(path.Base(strings.ReplaceAll(name, `\`, "/")), ".env")
}

// HideInFile hides secrets in a file of a project directory; what cannot be parsed is treated as plain text.
func HideInFile(name, text string) string {
	for _, part := range strings.FieldsFunc(name, func(r rune) bool { return r == '/' || r == '\\' }) {
		if SecretName(strings.TrimSuffix(part, path.Ext(part))) { // secrets/db.txt, api_token
			return Hidden
		}
	}
	switch ext := path.Ext(name); {
	case isEnv(name):
		env, ok := Env(text, nil)
		if !ok {
			return Hidden
		}
		var lines strings.Builder
		for _, name := range slices.Sorted(maps.Keys(env)) {
			lines.WriteString(name + "=" + HideInEnv(env)[name] + "\n")
		}
		return lines.String()
	case ext == ".yaml" || ext == ".yml" || ext == ".json":
		if safe, _, err := HideInYAML(text); err == nil {
			return safe
		}
		if safe, err := hideInDocuments(text); err == nil {
			return safe
		}
	}
	return HideInText(hideBelow(text))
}
