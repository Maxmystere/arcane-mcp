package server

import (
	"context"
	"fmt"
	"time"

	"getarcane.dev/types/v3"
	"github.com/Maxmystere/arcane-mcp/internal/arcane"
	"github.com/Maxmystere/arcane-mcp/internal/compose"
)

const (
	projectLabel = "com.docker.compose.project"
	serviceLabel = "com.docker.compose.service"
	maxText      = 20000 // characters of a file or a log
)

type host struct {
	EnvID string `json:"env_id,omitempty" jsonschema:"Docker host: an ID from list_environments. Default 0, the local one."`
}

func (h host) id() string {
	if h.EnvID == "" {
		return "0"
	}
	return h.EnvID
}

type page struct {
	Limit int `json:"limit,omitempty" jsonschema:"Most items to return: 50 by default, 200 at most."`
	Start int `json:"start,omitempty" jsonschema:"Items to skip, for the next page."`
}

func (p page) with(filter map[string]string) arcane.Page {
	if p.Limit <= 0 {
		p.Limit = 50
	}
	return arcane.Page{Start: max(0, p.Start), Limit: min(p.Limit, 200), Filter: filter}
}

type list[T any] struct {
	Total int64 `json:"total"`
	Items []T   `json:"items"`
	More  bool  `json:"has_more"`
}

// listed turns a page of Arcane's records into the short form an agent needs.
func listed[In, Out any](found types.Paginated[In], err error, short func(In) Out) (any, error) {
	if err != nil {
		return nil, err
	}
	out := list[Out]{Total: found.Pagination.TotalItems, Items: []Out{}, More: found.Pagination.HasNextPage}
	for _, item := range found.Data {
		out.Items = append(out.Items, short(item))
	}
	return out, nil
}

func (t *tools) hostName(ctx context.Context, env string) string {
	if found, err := arcane.Data[types.Environment](ctx, t.arcane, nil, "agents", env); err == nil && found.Name != "" {
		return "host " + found.Name
	}
	return "host " + env
}

// said is a text written by Arcane or a container, safe and short enough for an agent.
func said(text string, limit int) string { return oneLine(compose.HideInText(text), limit) }

// about returns said for texts about a project, which may quote any value of its .env file.
func (t *tools) about(ctx context.Context, env string) func(project, text string, limit int) string {
	seen := map[string]map[string]string{}
	return func(project, text string, limit int) string {
		variables, known := seen[project]
		if !known && project != "" && text != "" {
			if found, err := t.arcane.Project(ctx, env, project); err == nil {
				if files, err := t.files(ctx, env, found.ID); err == nil {
					variables, _ = compose.Env(files.EnvContent)
				}
			}
			seen[project] = variables
		}
		return said(compose.HideValues(text, variables), limit)
	}
}

func value[T any](p *T) (v T) {
	if p != nil {
		v = *p
	}
	return v
}

func yes(on bool) string {
	if on {
		return "true"
	}
	return "" // left out
}

func when(at time.Time) string {
	if at.IsZero() {
		return ""
	}
	return at.UTC().Format(time.RFC3339)
}

func size(bytes int64) string {
	switch amount := float64(bytes); {
	case bytes >= 1e9:
		return fmt.Sprintf("%.1f GB", amount/1e9)
	case bytes >= 1e6:
		return fmt.Sprintf("%.0f MB", amount/1e6)
	default:
		return fmt.Sprintf("%.0f kB", amount/1e3)
	}
}

func cut(text string) string {
	if runes := []rune(text); len(runes) > maxText {
		return string(runes[:maxText]) + fmt.Sprintf("\n[%d more characters]", len(runes)-maxText)
	}
	return text
}
