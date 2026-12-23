package server

import (
	"context"
	"net/url"
	"slices"
	"strconv"
	"strings"

	"getarcane.dev/types/v3"
	"github.com/Maxmystere/arcane-mcp/internal/arcane"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// ── activities and events ──

type listActivitiesIn struct {
	host
	page
	Search string `json:"search,omitempty" jsonschema:"Part of the name or message, such as a project's name."`
	Status string `json:"status,omitempty" jsonschema:"queued, running, success, failed or cancelled."`
}

type activityItem struct {
	ID      string `json:"activity_id"`
	Type    string `json:"type"`
	Status  string `json:"status"`
	Subject string `json:"subject,omitempty"`
	Message string `json:"message,omitempty"`
	Error   string `json:"error,omitempty"`
	By      string `json:"started_by,omitempty"`
	Started string `json:"started_at"`
	Seconds int64  `json:"seconds,omitempty"`
	text    string // what a search looks at: all of the texts, without secrets
}

// shortActivity needs about for the reasons of a failure; other messages quote no variables.
func shortActivity(a types.Activity, about func(project, text string, limit int) string) activityItem {
	project, subject := "", value(a.ResourceName)
	if a.Status == types.ActivityStatusFailed {
		if project = quoted(true, a.ResourceType, a.ResourceName); project == anyProject {
			subject = about(project, subject, 200)
		}
	}
	message, reason := about(project, a.LatestMessage, 0), about(project, value(a.Error), 0)
	item := activityItem{
		ID: a.ID, Type: string(a.Type), Status: string(a.Status), Subject: subject, Message: oneLine(message, 300), Error: oneLine(reason, 500),
		Started: when(a.StartedAt), Seconds: value(a.DurationMs) / 1000,
	}
	item.text = strings.Join([]string{item.Type, item.Subject, message, reason}, "\n")
	if a.StartedBy != nil {
		item.By = a.StartedBy.Username
	}
	return item
}

func (t *tools) listActivities(ctx context.Context, _ *mcp.CallToolRequest, in listActivitiesIn) (any, error) {
	filter := map[string]string{"status": in.Status, "sort": "startedAt", "order": "desc", "includeTotal": "true"}
	about := t.about(ctx, in.id())
	return searched(ctx, t, in.page, in.Search, filter, func(a types.Activity) (activityItem, string) {
		item := shortActivity(a, about)
		return item, item.text
	}, "agents", in.id(), "activities")
}

type getActivityIn struct {
	host
	ActivityID string `json:"activity_id" jsonschema:"ID from list_activities or from the result of a change."`
}

type activityDetails struct {
	activityItem
	Messages []string `json:"messages"`
}

func (t *tools) getActivity(ctx context.Context, _ *mcp.CallToolRequest, in getActivityIn) (any, error) {
	const newest = 100
	found, err := arcane.Data[types.ActivityDetail](ctx, t.arcane, url.Values{"limit": {strconv.Itoa(newest)}}, "agents", in.id(), "activities", in.ActivityID)
	if err != nil {
		return nil, err
	}
	about, project := t.about(ctx, in.id()), quoted(found.Activity.Status == types.ActivityStatusFailed, found.Activity.ResourceType, found.Activity.ResourceName)
	out := activityDetails{shortActivity(found.Activity, about), []string{}}
	for _, m := range found.Messages {
		line := about(project, m.Message, 300)
		if m.Level != types.ActivityMessageLevelInfo {
			line = string(m.Level) + ": " + line
		}
		out.Messages = append(out.Messages, line)
	}
	out.Messages = slices.Compact(out.Messages)
	return out, nil
}

type listEventsIn struct {
	host
	page
	Search   string `json:"search,omitempty" jsonschema:"Part of the title or name."`
	Severity string `json:"severity,omitempty" jsonschema:"info, success, warning or error."`
}

type eventItem struct {
	At       string `json:"at"`
	Severity string `json:"severity"`
	Type     string `json:"type"`
	Title    string `json:"title"`
	Details  string `json:"details,omitempty"`
	By       string `json:"by,omitempty"`
}

func (t *tools) listEvents(ctx context.Context, _ *mcp.CallToolRequest, in listEventsIn) (any, error) {
	filter := map[string]string{"severity": in.Severity, "sort": "timestamp", "order": "desc", "includeTotal": "true"}
	about := t.about(ctx, in.id())
	return searched(ctx, t, in.page, in.Search, filter, func(e types.Event) (eventItem, string) {
		project, name := "", value(e.ResourceName)
		if e.Severity == "error" || e.Severity == "warning" {
			if project = quoted(e.Severity == "error", e.ResourceType, e.ResourceName); project == anyProject {
				name = about(project, name, 0)
			}
		}
		title, details := about(project, e.Title, 0), about(project, e.Description, 0)
		return eventItem{when(e.Timestamp), e.Severity, e.Type, oneLine(title, 200), oneLine(details, 300), value(e.Username)},
			strings.Join([]string{title, details, name, value(e.Username)}, "\n")
	}, "events", "agent", in.id())
}

// ── vulnerabilities ──

type vulnerabilitySummary struct {
	Images    int            `json:"images"`
	Scanned   int            `json:"scanned_images"`
	Found     map[string]int `json:"found"`
	Fixable   int            `json:"actionable"`
	Scanner   string         `json:"scanner"`
	Important string         `json:"important,omitempty"`
}

func (t *tools) getVulnerabilitySummary(ctx context.Context, _ *mcp.CallToolRequest, in host) (any, error) {
	found, err := arcane.Data[types.EnvironmentVulnerabilitySummary](ctx, t.arcane, nil, "agents", in.id(), "vulnerabilities", "summary")
	if err != nil {
		return nil, err
	}
	scanner, err := arcane.Data[types.VulnerabilityScannerStatus](ctx, t.arcane, nil, "agents", in.id(), "vulnerabilities", "scanner")
	if err != nil {
		return nil, err
	}
	counts := value(found.Summary)
	out := vulnerabilitySummary{
		Images: found.TotalImages, Scanned: found.ScannedImages, Fixable: found.ActionableCount, Scanner: "not available",
		Found: map[string]int{"critical": counts.Critical, "high": counts.High, "medium": counts.Medium, "low": counts.Low, "unknown": counts.Unknown},
	}
	if scanner.Available {
		out.Scanner = "available, version " + scanner.Version
	}
	if found.ScannedImages < found.TotalImages {
		out.Important = "Not every image has been scanned, so there may be more. The user can start a scan in Arcane."
	}
	return out, nil
}

type listVulnerabilitiesIn struct {
	host
	page
	Severity string `json:"severity,omitempty" jsonschema:"CRITICAL, HIGH, MEDIUM, LOW or UNKNOWN."`
	Image    string `json:"image,omitempty" jsonschema:"Only this image, such as nginx:1.27."`
	Search   string `json:"search,omitempty" jsonschema:"Part of the CVE number or package."`
	Fixable  bool   `json:"fix_available,omitempty" jsonschema:"Only those a newer package version fixes."`
}

type vulnerabilityItem struct {
	ID        string `json:"id"`
	Severity  string `json:"severity"`
	Image     string `json:"image"`
	Package   string `json:"package"`
	Installed string `json:"installed"`
	Fixed     string `json:"fixed_in,omitempty"`
	Title     string `json:"title,omitempty"`
}

func (t *tools) listVulnerabilities(ctx context.Context, _ *mcp.CallToolRequest, in listVulnerabilitiesIn) (any, error) {
	filter := map[string]string{"severity": in.Severity, "imageName": in.Image, "search": in.Search, "fixAvailable": yes(in.Fixable), "sort": "severity", "order": "desc"}
	found, err := arcane.List[types.VulnerabilityWithImage](ctx, t.arcane, in.with(filter), "agents", in.id(), "vulnerabilities", "all")
	return listed(found, err, func(v types.VulnerabilityWithImage) vulnerabilityItem {
		return vulnerabilityItem{v.VulnerabilityID, string(v.Severity), v.ImageName, v.PkgName, v.InstalledVersion, v.FixedVersion, said(v.Title, 200)}
	})
}
