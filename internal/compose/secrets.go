// Package compose finds what a person should know about a compose file before it runs, and hides its secrets.
package compose

import (
	"path"
	"regexp"
	"strings"
	"unicode"

	"github.com/compose-spec/compose-go/v2/dotenv"
	"go.yaml.in/yaml/v3"
)

const (
	// Hidden replaces a secret in everything the model reads.
	Hidden = "[hidden]"
	// Placeholder is what an agent writes for a secret; a person replaces it in Arcane.
	Placeholder = "CHANGE_ME"
	// InComment is the name HideInYAML gives when only a comment looked like it held a secret.
	InComment = "a comment"
)

var (
	secretWord = map[string]bool{"pass": true, "pwd": true, "key": true, "auth": true, "dsn": true, "cookie": true, "pat": true}
	// AUTH_URL, TOKEN_TTL or PASSWORD_FILE are about a secret and do not hold one. A login inside a URL is found anyway.
	aboutSecret = map[string]bool{"file": true, "path": true, "dir": true, "url": true, "uri": true, "host": true, "port": true, "user": true, "username": true,
		"name": true, "enabled": true, "length": true, "ttl": true, "expiry": true, "expiration": true, "timeout": true, "method": true, "mode": true, "type": true, "algorithm": true}
	reference    = regexp.MustCompile(`\$\{[^{}]*\}`)
	secretPart   = regexp.MustCompile(`password|passwd|passphrase|requirepass|secret|token|apikey|credential|privatekey|authorization`)
	basicAuth    = regexp.MustCompile(`(basicauth|digestauth)\.users$`)
	onlyVariable = regexp.MustCompile(`^\$(\w+|\{\w+(:?\?[^{}]*)?\})$`)
	urlLogin     = regexp.MustCompile(`([A-Za-z][A-Za-z0-9+.-]*://)([^/\s@"']+)@`)
	pemBlock     = regexp.MustCompile(`(?s)-----BEGIN [A-Z0-9 ]+-----.*?(-----END [A-Z0-9 ]+-----|\z)`)
	xmlElement   = regexp.MustCompile(`<([\w.-]+)>([^<]+)</`)
	quotedPair   = regexp.MustCompile(`(["']([\w.-]+)["']\s*:\s*)("(?:[^"\\]|\\.)*"|'[^']*'|[^\s,{}\[\]"']+)`)
	assignment   = regexp.MustCompile(`^(\s*(?:[#;-]\s*|export\s+)*["']?([\w.-]+)["']?\s*[:=]\s*)(\S.*)$`)
)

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
		if secretWord[word] {
			return true
		}
	}
	return secretPart.MatchString(strings.Join(words, ""))
}

// literal reports whether a value under a secret's name is the secret itself and not a reference to it.
func literal(value string) bool {
	value = strings.Trim(strings.TrimSpace(value), `"'`)
	switch strings.ToLower(value) {
	case "", "true", "false", "null", strings.ToLower(Placeholder), Hidden:
		return false
	}
	return !onlyVariable.MatchString(value)
}

// hideInText hides secrets in one string: URL logins, NAME=value, --flag value, name: value, private keys.
func hideInText(text string) string {
	text = pemBlock.ReplaceAllString(text, Hidden)
	lines := strings.Split(text, "\n")
	for i, line := range lines {
		line = urlLogin.ReplaceAllStringFunc(line, func(match string) string {
			parts := urlLogin.FindStringSubmatch(match)
			user, password, found := strings.Cut(parts[2], ":")
			if !found && !literal(user) || found && !literal(password) {
				return match
			}
			return parts[1] + Hidden + "@"
		})
		line = hideValue(xmlElement, line, func(m []string) (string, string, string) { return "<" + m[1] + ">", m[2], "</" })
		line = hideValue(quotedPair, line, func(m []string) (string, string, string) { return m[1], m[3], "" })
		if m := assignment.FindStringSubmatch(line); m != nil && SecretName(m[2]) && literal(m[3]) {
			lines[i] = m[1] + Hidden
			continue
		}
		// "${NAME:?Set the password}" is one word.
		line = reference.ReplaceAllStringFunc(line, func(match string) string { return strings.ReplaceAll(match, " ", "\x00") })
		words := strings.Split(line, " ")
		for w, word := range words {
			name, value, found := strings.Cut(word, "=")
			if found && SecretName(name) && literal(value) {
				words[w] = name + "=" + Hidden
			} else if !found && strings.HasPrefix(word, "-") && w+1 < len(words) && SecretName(word) && literal(words[w+1]) {
				words[w+1] = Hidden
			}
		}
		lines[i] = strings.ReplaceAll(strings.Join(words, " "), "\x00", " ")
	}
	return strings.Join(lines, "\n")
}

// hideValue hides the values a pattern finds under a secret's name: parts splits a match into the name, the value and the rest.
func hideValue(pattern *regexp.Regexp, line string, parts func([]string) (string, string, string)) string {
	return pattern.ReplaceAllStringFunc(line, func(match string) string {
		m := pattern.FindStringSubmatch(match)
		before, value, after := parts(m)
		if !SecretName(strings.Trim(before, `<>"': `)) || !literal(value) {
			return match
		}
		return before + `"` + Hidden + `"` + after
	})
}

// HideValues hides the values of secret variables wherever a text quotes them.
func HideValues(text string, env map[string]string) string {
	for name, value := range env {
		if SecretName(name) && value != "" && value != Placeholder {
			text = strings.ReplaceAll(text, value, Hidden)
		}
	}
	return hideInText(text)
}

// HideInText hides secrets in a message or a file without a known structure.
func HideInText(text string) string { return hideInText(text) }

// hideInNode hides the secrets of a YAML tree in place and returns the names they stood under.
func hideInNode(node *yaml.Node, name string) (found []string) {
	hide := func(n *yaml.Node, under string) {
		n.Value, n.Tag, n.Style = Hidden, "!!str", yaml.DoubleQuotedStyle
		found = append(found, under)
	}
	hideInComments(node)
	switch node.Kind {
	case yaml.ScalarNode:
		if SecretName(name) && literal(node.Value) {
			hide(node, name)
		} else if safe := hideInText(node.Value); safe != node.Value {
			node.Value = safe
			found = append(found, strings.TrimSpace(name+" (inside the text)"))
		}
	case yaml.MappingNode:
		for i := 0; i+1 < len(node.Content); i += 2 {
			hideInComments(node.Content[i])
			found = append(found, hideInNode(node.Content[i+1], node.Content[i].Value)...)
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
			found = append(found, hideInNode(item, inherited)...)
		}
	case yaml.DocumentNode:
		for _, item := range node.Content {
			found = append(found, hideInNode(item, "")...)
		}
	}
	return found
}

func hideInComments(node *yaml.Node) {
	for _, comment := range []*string{&node.HeadComment, &node.LineComment, &node.FootComment} {
		*comment = hideInText(*comment)
	}
}

// HideInYAML returns the text without its secrets, and the names of what was hidden. Without secrets the text is untouched.
func HideInYAML(text string) (string, []string, error) {
	var doc yaml.Node
	if err := yaml.Unmarshal([]byte(text), &doc); err != nil {
		return "", nil, err
	}
	before, err := yaml.Marshal(&doc)
	if err != nil {
		return "", nil, err
	}
	found := hideInNode(&doc, "")
	after, err := yaml.Marshal(&doc)
	if err != nil || string(before) == string(after) {
		return text, nil, err
	}
	if len(found) == 0 {
		found = []string{InComment}
	}
	return string(after), found, nil
}

// HideInFile hides secrets in a file of a project directory; what cannot be parsed is treated as plain text.
func HideInFile(name, text string) string {
	if ext := path.Ext(name); ext == ".yaml" || ext == ".yml" || ext == ".json" {
		if safe, _, err := HideInYAML(text); err == nil {
			return hideInText(safe)
		}
	}
	return hideInText(text)
}

// Env parses a .env file. The error never quotes the file.
func Env(text string) (map[string]string, bool) {
	env, err := dotenv.ParseWithLookup(strings.NewReader(text), nil)
	return env, err == nil
}

// HideInEnv returns the variables with every secret hidden.
func HideInEnv(env map[string]string) map[string]string {
	safe := make(map[string]string, len(env))
	for name, value := range env {
		if SecretName(name) && value != "" && value != Placeholder { // even "$x": nothing is a reference any more
			value = Hidden
		}
		safe[name] = hideInText(value)
	}
	return safe
}
