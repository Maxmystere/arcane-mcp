package compose

import (
	"fmt"
	"maps"
	"regexp"
	"slices"
	"strings"

	"github.com/compose-spec/compose-go/v2/dotenv"
)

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

// masked is what a client or this server puts in place of a secret, such as *** in Hermes.
var masked = regexp.MustCompile(`^["']?(\*{3,}|\[hidden\]|«redacted.*)["']?$`)

var variableName = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`)

// WriteEnv renders a .env file. It refuses a secret: those are set by a person, in Arcane.
func WriteEnv(env map[string]string) (string, error) {
	var text strings.Builder
	for _, name := range slices.Sorted(maps.Keys(env)) {
		value, err := clean(name, env[name])
		if err != nil {
			return "", err
		}
		fmt.Fprintf(&text, "%s='%s'\n", name, value)
	}
	return text.String(), nil
}

// clean is a value as the .env file gets it from an agent, or why it may not.
func clean(name, value string) (string, error) {
	value = strings.TrimSpace(value)
	if SecretName(name) && (strings.Contains(value, Placeholder) || masked.MatchString(value)) {
		value = Placeholder // however the agent decorated or masked it
	}
	if !variableName.MatchString(name) {
		return "", fmt.Errorf("%.60q is not a valid variable name", name)
	}
	if strings.ContainsAny(value, "\n\r'") {
		return "", fmt.Errorf("the value of %.60s may not contain line breaks or single quotes", name)
	}
	if SecretName(name) && literal(value) || hideInText(value) != value {
		return "", fmt.Errorf("%.60s is a secret: send exactly %s as its value (what arrived is something else, %d characters long). The user sets the real one in Arcane; no tool can", name, Placeholder, len(value))
	}
	return value, nil
}

// EnvEdit is a changed .env file.
type EnvEdit struct {
	Text    string
	Changes []string // for the user, without secrets
	Kept    []string // secrets that are already set and stay as they are
}

// SetEnv changes and removes variables and leaves the rest of the file alone, comments and secrets included.
// A placeholder never replaces a secret that is already set.
func SetEnv(text string, set map[string]string, remove []string) (EnvEdit, error) {
	edit := EnvEdit{Text: text}
	old, ok := Env(text)
	if !ok {
		return edit, fmt.Errorf("the .env file cannot be parsed; the user has to change it in Arcane")
	}
	wanted := maps.Clone(old)
	for _, name := range slices.Sorted(maps.Keys(set)) {
		value, err := clean(name, set[name])
		if err != nil {
			return edit, err
		}
		before, exists := old[name]
		if value == Placeholder && before != "" && before != Placeholder {
			edit.Kept = append(edit.Kept, name)
			continue
		}
		if exists && before == value {
			continue
		}
		wanted[name] = value
		edit.replace(name, fmt.Sprintf("%s='%s'\n", name, value))
		line := ".env: " + name + " = " + HideInEnv(map[string]string{name: value})[name]
		if exists {
			line += " (was " + HideInEnv(map[string]string{name: before})[name] + ")"
		}
		edit.Changes = append(edit.Changes, line)
	}
	for _, name := range remove {
		if _, exists := old[name]; exists {
			delete(wanted, name)
			edit.replace(name, "")
			edit.Changes = append(edit.Changes, ".env: "+name+" is removed")
		}
	}
	// A value over several lines, a name written twice: better refuse than damage the file.
	after, ok := Env(edit.Text)
	for name, value := range wanted {
		_, touched := set[name]
		ok = ok && (after[name] == value || !touched && strings.Contains(text, "$")) // others may refer to a changed one
	}
	if !ok || len(after) != len(wanted) {
		return EnvEdit{Text: text}, fmt.Errorf("the .env file is written in a way that cannot be changed safely from here; the user has to do it in Arcane")
	}
	return edit, nil
}

func (e *EnvEdit) replace(name, line string) {
	pattern := regexp.MustCompile(`(?m)^[ \t]*(?:export[ \t]+)?` + regexp.QuoteMeta(name) + `[ \t]*=.*(?:\n|\z)`)
	if found := pattern.FindStringIndex(e.Text); found != nil {
		e.Text = e.Text[:found[0]] + line + e.Text[found[1]:]
		return
	}
	if e.Text != "" && !strings.HasSuffix(e.Text, "\n") {
		e.Text += "\n"
	}
	e.Text += line
}
