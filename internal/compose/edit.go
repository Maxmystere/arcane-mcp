package compose

import (
	"errors"
	"fmt"
	"slices"
	"strings"
)

// Edit is one replacement in a file.
type Edit struct {
	Old string `json:"old_text" jsonschema:"Text to replace, exactly as get_project_file shows it. It must occur once in the file."`
	New string `json:"new_text" jsonschema:"What stands there instead."`
}

var errHiddenFile = errors.New("this file is hidden completely, so no tool can write it. The user can do that in Arcane")

// Replace makes edits in a file: in the text as an agent sees it, where secrets are hidden, and at the same places in the
// real one. It returns the new file, and what an agent sees before and after. Its errors depend only on what an agent
// sees anyway. Otherwise they would tell whether a guess is a part of a secret.
func Replace(name, text string, edits []Edit) (file, before, after string, err error) {
	fail := func(i int, format string, args ...any) (string, string, string, error) {
		return "", "", "", fmt.Errorf("nothing was changed: in edit %d, %s", i+1, fmt.Sprintf(format, args...))
	}
	if before = HideInFile(name, text); before == Hidden {
		return "", "", "", errHiddenFile
	}
	after = before
	for i, edit := range edits {
		if n := strings.Count(after, edit.Old); n != 1 {
			return fail(i, "old_text occurs %d times in the file, not once. Copy it exactly as get_project_file shows it, with enough around it to be unique", n)
		}
		next := strings.Replace(after, edit.Old, edit.New, 1)
		if !slices.Equal(secretLines(after), secretLines(next)) {
			return fail(i, "a line with a hidden value would change, or %s would be written. Only the user can do that, in Arcane", Hidden)
		}
		safe := HideInFile(name, next)
		if safe == Hidden || strings.Count(safe, Hidden) != strings.Count(next, Hidden) || commented(name, next) > commented(name, after) {
			return fail(i, "new_text contains a secret or breaks the file. Write %s in place of a secret; the user sets the real value in Arcane", Placeholder)
		}
		// Of the places in the real text, the right one is where the change looks as it does to the agent. Inside a hidden
		// value nothing would look different at all.
		found, now, spaces := false, HideInFile(name, text), bare(next) == bare(after)
		same := func(a, b string) bool { return a == b || !spaces && bare(a) == bare(b) }
		for at := range len(text) + 1 {
			if !strings.HasPrefix(text[at:], edit.Old) {
				continue
			}
			changed := text[:at] + edit.New + text[at+len(edit.Old):]
			// YAML with a secret is shown with other spaces than it has.
			if seen := HideInFile(name, changed); same(seen, safe) && !same(seen, now) {
				text, found = changed, true
				break
			}
		}
		if !found {
			return fail(i, "the change cannot be made: it would show a hidden value, or the file has other spaces than get_project_file shows, as YAML with a secret does. Try a part of one line without the spaces before it")
		}
		after = next
	}
	return text, before, after, nil
}

// NewFile refuses the content of a new file with a secret in it.
func NewFile(name, content string) error {
	if strings.TrimSpace(content) == Placeholder {
		return nil
	}
	safe := HideInFile(name, content)
	if safe == Hidden {
		return errHiddenFile
	}
	if strings.Contains(content, Hidden) || strings.Contains(safe, Hidden) || commented(name, content) > 0 {
		return fmt.Errorf("the content contains a secret or %s. Write %s in place of a secret; the user sets the real value in Arcane", Hidden, Placeholder)
	}
	return nil
}

// Reveals tells whether a file shows under a new name what is hidden under the old one.
func Reveals(from, to, text string) bool {
	safe := HideInFile(from, text)
	return strings.Contains(safe, Hidden) && bare(HideInFile(to, text)) != bare(HideInFile(to, safe))
}

// commented counts the secrets in the comments of an .env file, which HideInFile leaves out.
func commented(name, text string) int {
	if !isEnv(name) {
		return 0
	}
	return strings.Count(hideInText(text), Hidden) - strings.Count(text, Hidden)
}

func secretLines(text string) (lines []string) {
	for line := range strings.SplitSeq(text, "\n") {
		if strings.Contains(line, Hidden) {
			lines = append(lines, line)
		}
	}
	return lines
}

// bare is a text without its spaces and line breaks.
func bare(text string) string { return strings.Join(strings.Fields(text), "") }
