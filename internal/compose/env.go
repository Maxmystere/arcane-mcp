package compose

import (
	"cmp"
	"fmt"
	"maps"
	"regexp"
	"slices"
	"strings"

	"github.com/compose-spec/compose-go/v2/dotenv"
)

// Env parses a .env file, with the global variables its values refer to. Without them (nil) a reference stays as it is
// written: an empty value would look as if nothing was set. The error never quotes the file.
func Env(text string, globals map[string]string) (map[string]string, bool) {
	env, err := dotenv.ParseWithLookup(strings.NewReader(text), nil)
	if err != nil {
		return env, false
	}
	own := env
	env, err = dotenv.ParseWithLookup(strings.NewReader(text), func(name string) (string, bool) {
		if value, ok := globals[name]; ok {
			return value, true
		}
		if _, ok := own[name]; ok || globals != nil {
			return "", false
		}
		return "${" + name + "}", true
	})
	return env, err == nil
}

// HideInEnv returns the variables with every secret hidden, by its name or because it is marked as one.
func HideInEnv(env map[string]string, marked ...string) map[string]string {
	safe := make(map[string]string, len(env))
	for name, value := range env {
		if SecretName(name) && !harmless(value) || slices.Contains(marked, name) { // even "$x": nothing is a reference any more
			value = Hidden
		}
		safe[name] = HideValues(value, env, marked...) // it may repeat another variable
	}
	return safe
}

// masked is what a client or this server puts in place of a secret, such as *** in Hermes.
var masked = regexp.MustCompile(`^["']?(\*{3,}|\[hidden\]|«redacted.*)["']?$`)

var variableName = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`)

// clean is a value as the .env file gets it from an agent, or why it may not. Secrets are set by a person, in Arcane.
func clean(name, value string) (string, error) {
	value = strings.TrimSpace(value)
	if SecretName(name) && (placeholder.MatchString(value) || masked.MatchString(value)) {
		value = Placeholder // however the agent decorated or masked it
	}
	if !variableName.MatchString(name) {
		return "", fmt.Errorf("%.60q is not a valid variable name", name)
	}
	if strings.ContainsAny(value, "\n\r'") {
		return "", fmt.Errorf("the value of %.60s may not contain line breaks or single quotes", name)
	}
	// SetEnv writes single quotes, so "$x" is no reference but the secret itself.
	plain := strings.ReplaceAll(value, "$", "x")
	if SecretName(name) && !harmless(value) || hideInText(plain) != plain {
		return "", fmt.Errorf("%.60s is a secret, so send exactly %s as its value (what arrived is something else, %d characters long). The user sets the real one in Arcane; no tool can. Text that contains a secret belongs in the compose file, with ${NAME} in its place", name, Placeholder, len(value))
	}
	if strings.Contains(value, Hidden) {
		return "", fmt.Errorf("the value of %.60s contains %s: it was copied from an answer that hides a secret", name, Hidden)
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
	old, ok := Env(text, nil)
	if !ok {
		return edit, fmt.Errorf("the .env file cannot be parsed; the user has to change it in Arcane")
	}
	wanted := maps.Clone(old)
	for _, name := range slices.Sorted(maps.Keys(set)) {
		before, exists := old[name]
		value := set[name]
		if SecretName(name) && masked.MatchString(strings.TrimSpace(value)) {
			value = Placeholder
		}
		if (placeholder.MatchString(value) || strings.Contains(value, Hidden)) && before != "" && !placeholder.MatchString(before) {
			edit.Kept = append(edit.Kept, name)
			continue
		}
		value, err := clean(name, value)
		if err != nil {
			return edit, err
		}
		if exists && before == value {
			continue
		}
		if SecretName(name) && !harmless(before) { // by "" or "true"
			return edit, fmt.Errorf("%.60s is set already, and only the user can change it, in Arcane", name)
		}
		wanted[name] = value
		edit.replace(name, fmt.Sprintf("%s='%s'\n", name, value))
		line := ".env: " + name + " = " + cmp.Or(HideInEnv(wanted)[name], "(empty)")
		if exists {
			line += " (was " + cmp.Or(HideInEnv(old)[name], "empty") + ")"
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
	after, ok := Env(edit.Text, nil)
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
