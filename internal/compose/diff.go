package compose

import (
	"slices"
	"strings"
)

// Diff lists the lines that differ, "- old" and "+ new", under a line "@ services > web" that says where they stand.
func Diff(before, after string) []string {
	oldFile, newFile := strings.Split(strings.TrimRight(before, "\n"), "\n"), strings.Split(strings.TrimRight(after, "\n"), "\n")
	a, b := oldFile, newFile
	oldStart, newStart := 0, 0
	for len(a) > 0 && len(b) > 0 && a[0] == b[0] {
		a, b, oldStart, newStart = a[1:], b[1:], oldStart+1, newStart+1
	}
	for len(a) > 0 && len(b) > 0 && a[len(a)-1] == b[len(b)-1] {
		a, b = a[:len(a)-1], b[:len(b)-1]
	}
	// common[i][j] is the number of lines a[i:] and b[j:] can share.
	common := make([][]int32, len(a)+1)
	if len(a)*len(b) > 4_000_000 { // too many to compare: all of a goes, all of b comes
		common = nil
	}
	for i := range common {
		common[i] = make([]int32, len(b)+1)
	}
	for i := len(a) - 1; i >= 0 && common != nil; i-- {
		for j := len(b) - 1; j >= 0; j-- {
			if common[i][j] = max(common[i+1][j], common[i][j+1]); a[i] == b[j] {
				common[i][j] = common[i+1][j+1] + 1
			}
		}
	}
	var lines []string
	place, apart := "top level", true // apart from the change before
	add := func(sign, line string, file []string, at int) {
		if strings.TrimSpace(line) == "" {
			return
		}
		here := parents(file, at)
		if inside := here == place || !apart && strings.HasPrefix(here, place+" > "); !inside {
			lines, place = append(lines, "@ "+here), here
		}
		lines, apart = append(lines, sign+line), false
	}
	for i, j := 0, 0; i < len(a) || j < len(b); {
		switch {
		case common != nil && i < len(a) && j < len(b) && a[i] == b[j]:
			i, j, apart = i+1, j+1, true
		case j == len(b) || i < len(a) && (common == nil || common[i+1][j] >= common[i][j+1]):
			add("- ", a[i], oldFile, oldStart+i)
			i++
		default:
			add("+ ", b[j], newFile, newStart+j)
			j++
		}
	}
	return lines
}

// parents names the YAML keys a line stands under, such as "services > web > environment".
func parents(file []string, at int) string {
	indent := func(line string) int { return len(line) - len(strings.TrimLeft(line, " ")) }
	var keys []string
	level := indent(file[at])
	if strings.HasPrefix(strings.TrimSpace(file[at]), "- ") {
		level++ // a list may stand as far left as its key
	}
	for i := at - 1; i >= 0 && level > 0; i-- {
		key := strings.TrimSpace(file[i])
		if key == "" || key[0] == '#' || indent(file[i]) >= level {
			continue
		}
		if name, _, found := strings.Cut(key, ":"); found && !strings.HasPrefix(key, "- ") {
			keys, level = append(keys, name), indent(file[i])
		}
	}
	if len(keys) == 0 {
		return "top level"
	}
	slices.Reverse(keys)
	return strings.Join(keys, " > ")
}
