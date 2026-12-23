package server

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"slices"
	"strings"
	"time"

	"getarcane.dev/types/v3"
	"github.com/Maxmystere/arcane-mcp/internal/arcane"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// ── image updates ──

type checkUpdatesIn struct {
	host
	Project string `json:"project,omitempty" jsonschema:"Only the images of this project. Default: every image of the host."`
}

type imageUpdate struct {
	Image string `json:"image"`
	What  string `json:"what"`
}

func newImageUpdate(ref, kind, current, latest string) imageUpdate {
	if kind == "tag" {
		return imageUpdate{ref, "version " + latest + " exists (now " + current + "): change the tag with update_project"}
	}
	return imageUpdate{ref, "a newer build of the same tag exists: update_project_images installs it"}
}

type updateReport struct {
	Checked int           `json:"checked_images"`
	Updates []imageUpdate `json:"updates"`
	Failed  []string      `json:"could_not_be_checked,omitempty"`
	Next    string        `json:"next,omitempty"`
}

func (t *tools) checkImageUpdates(ctx context.Context, _ *mcp.CallToolRequest, in checkUpdatesIn) (any, error) {
	out := updateReport{Updates: []imageUpdate{}}
	add := func(ref, kind, current, latest, problem string, found bool) {
		out.Checked++
		if problem != "" {
			out.Failed = append(out.Failed, ref+": "+said(problem, 200))
		} else if found {
			out.Updates = append(out.Updates, newImageUpdate(ref, kind, current, latest))
		}
	}
	if in.Project != "" {
		found, err := t.arcane.Project(ctx, in.id(), in.Project)
		if err != nil {
			return nil, err
		}
		info, err := arcane.Send[types.ProjectUpdateInfo](ctx, t.arcane, http.MethodPost, nil, struct{}{}, "agents", in.id(), "updater", "projects", found.ID, "check")
		if err != nil {
			return nil, err
		}
		for ref, u := range info.UpdateInfoByRef {
			add(ref, u.UpdateType, u.CurrentVersion, u.LatestVersion, u.Error, u.HasUpdate)
		}
	} else {
		all, err := arcane.Send[types.ImageUpdateBatchResponse](ctx, t.arcane, http.MethodPost, map[string][]string{"action": {"all"}}, struct{}{}, "agents", in.id(), "images", "updates", "check")
		if err != nil {
			return nil, err
		}
		for ref, u := range all {
			if u != nil {
				add(ref, u.UpdateType, u.CurrentVersion, u.LatestVersion, u.Error, u.HasUpdate)
			}
		}
		if len(out.Updates) > 0 {
			out.Next = "list_projects with has_update shows which projects use them."
		}
	}
	slices.SortFunc(out.Updates, func(a, b imageUpdate) int { return strings.Compare(a.Image, b.Image) })
	slices.Sort(out.Failed)
	return out, nil
}

// ── prune ──

func (t *tools) pruneSystem(ctx context.Context, req *mcp.CallToolRequest, in host) (any, error) {
	c := change{action: "Clean up", target: t.hostName(ctx, in.id()), several: true}
	if err := t.prunable(ctx, in.id(), &c); err != nil {
		return nil, err
	}
	if len(c.choices) == 0 {
		return map[string]string{"done": "nothing to remove; everything on this host is in use"}, nil
	}
	picked, err := t.approve.ask(req, c)
	if err != nil {
		return nil, err
	}
	var order types.PruneAllRequest
	for _, choice := range picked {
		switch choice {
		case "containers":
			order.Containers = &types.PruneContainersOptions{Mode: types.PruneContainerModeStopped}
			order.Networks = &types.PruneNetworksOptions{Mode: types.PruneNetworkModeUnused}
		case "images":
			order.Images = &types.PruneImagesOptions{Mode: types.PruneImageModeAll}
			order.BuildCache = &types.PruneBuildCacheOptions{Mode: types.PruneBuildCacheModeUnused}
		case "volumes":
			order.Volumes = &types.PruneVolumesOptions{Mode: types.PruneVolumeModeAll}
		}
	}
	started, err := arcane.Send[types.PruneAllResult](ctx, t.arcane, http.MethodPost, nil, order, "agents", in.id(), "system", "prune")
	if err != nil {
		return nil, err
	}
	if !started.Success || len(started.Errors) > 0 {
		return nil, fmt.Errorf("the clean-up failed, some things may be removed already: %s", strings.Join(started.Errors, "; "))
	}
	// Arcane answers at once and removes in the background.
	id := value(started.ActivityID)
	for wait := time.Now().Add(2 * time.Minute); id != "" && time.Now().Before(wait); {
		run, err := arcane.Data[types.ActivityDetail](ctx, t.arcane, nil, "agents", in.id(), "activities", id)
		if err != nil {
			return nil, fmt.Errorf("it was started (activity %s), but its end is unknown: %w", id, err)
		}
		if a := run.Activity; a.Status != types.ActivityStatusQueued && a.Status != types.ActivityStatusRunning {
			key := "removed"
			if a.Status != types.ActivityStatusSuccess {
				key = "partly_or_not_removed"
			}
			return map[string]any{key: picked, "result": shortActivity(a, t.about(ctx, in.id()))}, nil
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(time.Second):
		}
	}
	return map[string]any{"started": picked, "activity_id": id, "next": "It still runs in the background; get_activity shows how it ended."}, nil
}

// prunable fills in what could go and offers only what exists.
func (t *tools) prunable(ctx context.Context, env string, c *change) error {
	containers, err := arcane.All[types.ContainerSummary](ctx, t.arcane, map[string]string{"includeInternal": "true", "includeHidden": "true"}, "agents", env, "containers")
	if err != nil {
		return err
	}
	idle := map[string]string{"inUse": "false"}
	networks, err := arcane.All[types.NetworkSummary](ctx, t.arcane, idle, "agents", env, "networks")
	if err != nil {
		return err
	}
	images, err := arcane.All[types.ImageSummary](ctx, t.arcane, idle, "agents", env, "images")
	if err != nil {
		return err
	}
	volumes, err := arcane.All[types.Volume](ctx, t.arcane, map[string]string{"inUse": "false", "includeInternal": "true"}, "agents", env, "volumes")
	if err != nil {
		return err
	}
	disk, err := arcane.Data[types.SystemDiskUsage](ctx, t.arcane, nil, "agents", env, "system", "df")
	if err != nil {
		return err
	}

	var stopped, freed, released, free, untagged, tagged, local, data []string
	needed := map[string]bool{} // by containers that stay
	idling := func(c types.ContainerSummary) bool {
		return slices.Contains([]string{"exited", "created", "dead"}, c.State)
	}
	for _, stays := range []bool{true, false} {
		for _, item := range containers {
			if idling(item) == stays {
				continue
			}
			if !stays {
				stopped = append(stopped, containerName(item))
			}
			if stays {
				needed[item.ImageID] = true
			} else if !needed[item.ImageID] {
				needed[item.ImageID], released = true, append(released, item.Image)
			}
			for _, m := range item.Mounts {
				if m.Type == "volume" && !stays && !needed[m.Name] {
					freed = append(freed, m.Name)
				}
				needed[m.Name] = true
			}
		}
	}
	for _, n := range networks {
		if !n.IsDefault {
			free = append(free, n.Name)
		}
	}
	for _, i := range images {
		if len(i.RepoTags) == 0 {
			untagged = append(untagged, i.ID)
			continue
		}
		tagged = append(tagged, i.RepoTags...)
		if len(i.RepoDigests) == 0 || i.UpdateInfo != nil && i.UpdateInfo.UpdateType == "local" {
			local = append(local, i.RepoTags...)
		}
	}
	for _, v := range volumes {
		data = append(data, v.Name)
	}

	tell := func(what string, names []string) {
		if len(names) > 0 {
			c.details = append(c.details, fmt.Sprintf("%s (%d): %s", what, len(names), strings.Join(names, ", ")))
		}
	}
	tell("Stopped containers", stopped)
	tell("Unused networks", free)
	tell("Unused images, "+size(disk.UnusedImagesBytes), tagged)
	if len(untagged) > 0 {
		c.details = append(c.details, fmt.Sprintf("Images without a name: %d", len(untagged)))
	}
	if disk.BuildCacheBytes > 0 {
		c.details = append(c.details, "Build cache: "+size(disk.BuildCacheBytes))
	}
	if len(stopped)+len(free) > 0 {
		c.choices = append(c.choices, choice{"containers", "Stopped containers and unused networks"})
	}
	if len(images) > 0 || disk.BuildCacheBytes > 0 {
		c.choices = append(c.choices, choice{"images", "Unused images and build cache"})
	}
	if len(data)+len(freed) > 0 {
		c.choices = append(c.choices, choice{"volumes", "Unused volumes: deletes their data"})
	}
	warn := func(text string, names []string) {
		for part := range slices.Chunk(names, 3) {
			c.warnings = append(c.warnings, text+strings.Join(part, ", "))
		}
	}
	warn("Not downloadable again, built or loaded by hand: ", local)
	warn("Unused volume, its data cannot be restored: ", data)
	warn("With stopped containers and images both chosen, these images go too: ", released)
	warn("With stopped containers and volumes both chosen, this data goes too: ", freed)
	return nil
}

// ── Arcane itself ──

type upgradeStatus struct {
	Host      string `json:"on"`
	Current   string `json:"current_version"`
	Newest    string `json:"newest_version,omitempty"`
	Available bool   `json:"update_available"`
	Possible  bool   `json:"can_upgrade_itself"`
	Reason    string `json:"message,omitempty"`
	Notes     string `json:"release_notes,omitempty"`
	LastJob   string `json:"last_upgrade,omitempty"`
}

func (t *tools) upgradeStatus(ctx context.Context, env string) (upgradeStatus, error) {
	version, err := arcane.Data[types.VersionInfo](ctx, t.arcane, nil, "agents", env, "version")
	if err != nil {
		return upgradeStatus{}, err
	}
	able, err := arcane.Get[types.UpgradeCheckResult](ctx, t.arcane, nil, "agents", env, "system", "upgrade", "check")
	if err != nil {
		return upgradeStatus{}, err
	}
	out := upgradeStatus{
		Host: t.hostName(ctx, env), Current: version.CurrentVersion, Newest: version.NewestVersion, Available: version.UpdateAvailable,
		Possible: able.CanUpgrade, Notes: version.ReleaseURL,
	}
	if !able.CanUpgrade {
		out.Reason = said(able.Message, 300)
	}
	// There is no job before the first upgrade; Arcane answers 404 then.
	if job, err := arcane.Data[types.UpgradeJob](ctx, t.arcane, nil, "agents", env, "system", "upgrade", "jobs", "current"); err == nil {
		out.LastJob = strings.TrimSpace(job.Status + " " + when(job.CreatedAt) + " " + said(value(job.Error), 300))
	}
	return out, nil
}

func (t *tools) checkArcaneUpgrade(ctx context.Context, _ *mcp.CallToolRequest, in host) (any, error) {
	return t.upgradeStatus(ctx, in.id())
}

func (t *tools) upgradeArcane(ctx context.Context, req *mcp.CallToolRequest, in host) (any, error) {
	now, err := t.upgradeStatus(ctx, in.id())
	if err != nil {
		return nil, err
	}
	if !now.Available {
		return nil, fmt.Errorf("Arcane %s on %s is already the newest version", now.Current, now.Host)
	}
	if !now.Possible {
		return nil, errors.New("Arcane cannot upgrade itself there: " + now.Reason)
	}
	if _, err := t.approve.ask(req, change{
		action: "Upgrade Arcane on", target: now.Host, choices: []choice{{"yes", "Yes, upgrade"}},
		details:  []string{"From " + now.Current + " to " + now.Newest, "What is new: " + now.Notes},
		warnings: []string{"Arcane restarts and cannot be reached for a moment. Back up its data first."},
	}); err != nil {
		return nil, err
	}
	job, err := arcane.Send[types.UpgradeJob](ctx, t.arcane, http.MethodPost, nil, struct{}{}, "agents", in.id(), "system", "upgrade", "jobs")
	return map[string]string{"started": now.Current + " to " + now.Newest, "status": job.Status, "next": "Arcane restarts now. Call check_arcane_upgrade in a minute."}, err
}
