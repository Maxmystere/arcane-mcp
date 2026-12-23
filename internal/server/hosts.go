package server

import (
	"context"
	"fmt"
	"maps"
	"net"
	"regexp"
	"slices"
	"strings"

	"getarcane.dev/types/v3"
	"github.com/Maxmystere/arcane-mcp/internal/arcane"
	"github.com/Maxmystere/arcane-mcp/internal/compose"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// ── hosts ──

type environmentItem struct {
	ID     string `json:"env_id"`
	Name   string `json:"name"`
	Status string `json:"status"`
	Seen   string `json:"last_seen,omitempty"`
	Off    bool   `json:"disabled,omitempty"`
}

func (t *tools) listEnvironments(ctx context.Context, _ *mcp.CallToolRequest, in page) (any, error) {
	found, err := arcane.List[types.Environment](ctx, t.arcane, in.with(nil), "agents")
	return listed(found, err, func(e types.Environment) environmentItem {
		return environmentItem{e.ID, e.Name, e.Status, when(value(e.LastSeen)), !e.Enabled}
	})
}

type hostInfo struct {
	Name       string            `json:"name"`
	System     string            `json:"system"`
	Docker     string            `json:"docker"`
	CPUs       int               `json:"cpus"`
	Memory     string            `json:"memory"`
	Containers string            `json:"containers"`
	Images     int               `json:"images"`
	Unused     map[string]string `json:"disk_space_of_unused"`
	Warnings   []string          `json:"warnings,omitempty"`
}

func (t *tools) getHostInfo(ctx context.Context, _ *mcp.CallToolRequest, in host) (any, error) {
	info, err := arcane.Get[types.DockerInfo](ctx, t.arcane, nil, "agents", in.id(), "system", "docker", "info")
	if err != nil {
		return nil, err
	}
	disk, err := arcane.Data[types.SystemDiskUsage](ctx, t.arcane, nil, "agents", in.id(), "system", "df")
	if err != nil {
		return nil, err
	}
	return hostInfo{
		Name: info.Name, System: info.OperatingSystem + ", " + info.Architecture, Docker: info.ServerVersion, CPUs: info.NCPU, Memory: size(info.MemTotal),
		Containers: fmt.Sprintf("%d running, %d stopped, %d paused", info.ContainersRunning, info.ContainersStopped, info.ContainersPaused), Images: info.Images,
		Unused: map[string]string{
			"images": size(disk.UnusedImagesBytes), "build_cache": size(disk.BuildCacheBytes), "volumes": size(disk.UnusedVolumesBytes), "stopped_containers": size(disk.StoppedContainersBytes),
		},
		Warnings: info.Warnings,
	}, nil
}

// ── containers ──

type listContainersIn struct {
	host
	page
	Project string `json:"project,omitempty" jsonschema:"Only containers of this Compose project."`
	Search  string `json:"search,omitempty" jsonschema:"Part of the name or image."`
	Status  string `json:"status,omitempty" jsonschema:"running, exited, paused, restarting, created or dead."`
}

type containerItem struct {
	Name    string   `json:"name"`
	Image   string   `json:"image"`
	State   string   `json:"state"`
	Status  string   `json:"status"`
	Project string   `json:"project,omitempty"`
	Service string   `json:"service,omitempty"`
	Ports   []string `json:"ports,omitempty"`
}

func (t *tools) listContainers(ctx context.Context, _ *mcp.CallToolRequest, in listContainersIn) (any, error) {
	filter := map[string]string{"search": in.Search, "status": in.Status}
	if in.Project != "" {
		filter["label"] = projectLabel + "=" + in.Project
	}
	found, err := arcane.List[types.ContainerSummary](ctx, t.arcane, in.with(filter), "agents", in.id(), "containers")
	return listed(found, err, func(c types.ContainerSummary) containerItem {
		return containerItem{containerName(c), c.Image, c.State, c.Status, c.Labels[projectLabel], c.Labels[serviceLabel], ports(c.Ports)}
	})
}

func ports(all []types.ContainerPort) (published []string) {
	for _, p := range all {
		if p.PublicPort != 0 {
			port := fmt.Sprintf("%d->%d/%s", p.PublicPort, p.PrivatePort, p.Type)
			if p.IP != "" && p.IP != "0.0.0.0" && p.IP != "::" {
				port = net.JoinHostPort(p.IP, port)
			}
			published = append(published, port)
		}
	}
	slices.Sort(published)
	return slices.Compact(published) // IPv4 and IPv6
}

func containerName(c types.ContainerSummary) string {
	if len(c.Names) == 0 {
		return c.ID[:min(12, len(c.ID))]
	}
	return strings.TrimPrefix(c.Names[0], "/")
}

type containerIn struct {
	host
	Container string `json:"container" jsonschema:"Name of the container, as in list_containers."`
}

type containerDetails struct {
	Name     string            `json:"name"`
	Image    string            `json:"image"`
	State    string            `json:"state"`
	Health   string            `json:"health,omitempty"`
	ExitCode int               `json:"exit_code,omitempty"`
	Started  string            `json:"started_at,omitempty"`
	Finished string            `json:"finished_at,omitempty"`
	Restart  string            `json:"restart_policy,omitempty"`
	Command  string            `json:"command,omitempty"`
	User     string            `json:"user,omitempty"`
	Root     bool              `json:"privileged,omitempty"`
	Memory   string            `json:"memory_limit,omitempty"`
	Ports    []string          `json:"ports,omitempty"`
	Networks map[string]string `json:"networks,omitempty"`
	Mounts   []string          `json:"mounts,omitempty"`
	Env      map[string]string `json:"env,omitempty"`
	Labels   map[string]string `json:"labels,omitempty"`
}

func (t *tools) inspectContainer(ctx context.Context, _ *mcp.CallToolRequest, in containerIn) (any, error) {
	c, err := arcane.Data[types.ContainerDetails](ctx, t.arcane, nil, "agents", in.id(), "containers", in.Container)
	if err != nil {
		return nil, err
	}
	out := containerDetails{
		Name: strings.TrimPrefix(c.Name, "/"), Image: c.Image, State: c.State.Status, ExitCode: c.State.ExitCode, Started: c.State.StartedAt, Restart: c.HostConfig.RestartPolicy,
		User: c.Config.User, Root: c.HostConfig.Privileged, Ports: ports(c.Ports), Networks: map[string]string{}, Env: map[string]string{}, Labels: map[string]string{},
	}
	if c.State.Health != nil {
		out.Health = c.State.Health.Status
	}
	if !c.State.Running {
		out.Finished = c.State.FinishedAt
	}
	if c.HostConfig.Memory > 0 {
		out.Memory = size(c.HostConfig.Memory)
	}
	for name, network := range c.NetworkSettings.Networks {
		out.Networks[name] = network.IPAddress
	}
	for _, m := range c.Mounts {
		source := m.Source
		if m.Name != "" {
			source = "volume " + m.Name
		}
		if !m.RW {
			source += " (read-only)"
		}
		out.Mounts = append(out.Mounts, m.Destination+" <- "+source)
	}
	out.Command = said(compose.HideValues(strings.Join(append(c.Config.Entrypoint, c.Config.Cmd...), " "), containerSecrets(c)), 500)
	maps.Copy(out.Env, containerEnv(c))
	for _, name := range c.SecretEnvKeys {
		out.Env[name] = compose.Hidden
	}
	out.Env = compose.HideInEnv(out.Env)
	for name, content := range c.Labels {
		if !strings.HasPrefix(name, "com.docker.") && !strings.HasPrefix(name, "org.opencontainers.") {
			out.Labels[name] = content
		}
	}
	out.Labels = compose.HideInEnv(out.Labels)
	return out, nil
}

func containerEnv(c types.ContainerDetails) map[string]string {
	env := map[string]string{}
	for _, variable := range c.Config.Env {
		name, content, _ := strings.Cut(variable, "=")
		env[name] = content
	}
	return env
}

// containerSecrets is containerEnv for hiding: what Arcane knows to be secret gets a name that says so.
func containerSecrets(c types.ContainerDetails) map[string]string {
	env := containerEnv(c)
	for _, name := range c.SecretEnvKeys {
		env[name+"_SECRET"] = env[name]
	}
	return env
}

type logsIn struct {
	containerIn
	Tail   int    `json:"tail,omitempty" jsonschema:"How many of the newest lines: 100 by default, 1000 at most."`
	Search string `json:"search,omitempty" jsonschema:"Only lines that contain this text, in any case."`
}

type logLines struct {
	Container string `json:"container"`
	Matching  int    `json:"matching_lines"`
	Shown     int    `json:"shown"`
	Log       string `json:"log"`
}

var terminalCodes = regexp.MustCompile(`\x1b\[[0-9;?]*[A-Za-z]`)

func hideInLog(line string, env map[string]string) string {
	return compose.HideInText(compose.HideValues(line, env))
}

// wantedLines picks the lines of a log. The search sees what the agent sees: else it could guess a hidden value piece by piece.
func wantedLines(search string, env map[string]string) func(string) (string, bool) {
	search = strings.ToLower(search)
	inKey := 0 // lines a private key may still have
	return func(line string) (string, bool) {
		line = terminalCodes.ReplaceAllString(line, "")
		if strings.Contains(line, "-----BEGIN ") {
			inKey = 100
		}
		if inKey > 0 {
			inKey--
			if strings.Contains(line, "-----END ") {
				inKey = 0
			}
			return compose.Hidden, search == ""
		}
		if search == "" {
			return line, true // hidden later, if it is still among the newest
		}
		if !strings.Contains(strings.ToLower(line), search) {
			return "", false
		}
		line = hideInLog(line, env)
		return line, strings.Contains(strings.ToLower(line), search)
	}
}

func (t *tools) getContainerLogs(ctx context.Context, _ *mcp.CallToolRequest, in logsIn) (any, error) {
	if in.Tail <= 0 {
		in.Tail = 100
	}
	c, err := arcane.Data[types.ContainerDetails](ctx, t.arcane, nil, "agents", in.id(), "containers", in.Container)
	if err != nil {
		return nil, err
	}
	secrets := containerSecrets(c)
	lines, matching, err := t.arcane.Logs(ctx, in.id(), in.Container, min(in.Tail, 1000), wantedLines(in.Search, secrets))
	if err != nil {
		return nil, err
	}
	for i, line := range lines {
		lines[i] = hideInLog(line, secrets)
	}
	// The newest lines win when it is too long.
	length, first := 0, len(lines)
	for first > 0 && length < maxText {
		first--
		if runes := []rune(lines[first]); len(runes) > 1000 {
			lines[first] = string(runes[:1000]) + "..."
		}
		length += len(lines[first])
	}
	lines = lines[first:]
	if matching == 0 {
		lines = nil
	}
	return logLines{in.Container, matching, len(lines), strings.Join(lines, "\n")}, nil
}

// ── volumes and networks ──

type listVolumesIn struct {
	host
	page
	Search string `json:"search,omitempty" jsonschema:"Part of the name."`
	Unused bool   `json:"unused,omitempty" jsonschema:"Only volumes no container uses."`
	Sizes  bool   `json:"sizes,omitempty" jsonschema:"Also measure how large they are. Slow."`
}

type volumeItem struct {
	Name    string   `json:"name"`
	Project string   `json:"project,omitempty"`
	InUse   bool     `json:"in_use"`
	UsedBy  []string `json:"used_by,omitempty"`
	Size    string   `json:"size,omitempty"`
	Created string   `json:"created,omitempty"`
}

func (t *tools) listVolumes(ctx context.Context, _ *mcp.CallToolRequest, in listVolumesIn) (any, error) {
	sizes := map[string]string{}
	if in.Sizes {
		type volumeSize struct {
			Name string `json:"name"`
			Size int64  `json:"size"`
		}
		measured, err := arcane.Data[[]volumeSize](ctx, t.arcane, nil, "agents", in.id(), "volumes", "sizes")
		if err != nil {
			return nil, err
		}
		for _, v := range measured {
			sizes[v.Name] = size(v.Size)
		}
	}
	found, err := arcane.List[types.Volume](ctx, t.arcane, in.with(map[string]string{"search": in.Search, "inUse": unused(in.Unused)}), "agents", in.id(), "volumes")
	return listed(found, err, func(v types.Volume) volumeItem {
		item := volumeItem{Name: v.Name, Project: v.Labels[projectLabel], InUse: v.InUse, Size: sizes[v.Name], Created: v.CreatedAt}
		for _, name := range v.ContainerNames {
			item.UsedBy = append(item.UsedBy, strings.TrimPrefix(name, "/"))
		}
		slices.Sort(item.UsedBy)
		return item
	})
}

func unused(only bool) string {
	if only {
		return "false"
	}
	return "" // left out
}

type listNetworksIn struct {
	host
	page
	Search string `json:"search,omitempty" jsonschema:"Part of the name."`
	Unused bool   `json:"unused,omitempty" jsonschema:"Only networks no container is attached to."`
}

type networkItem struct {
	Name    string   `json:"name"`
	Driver  string   `json:"driver"`
	Project string   `json:"project,omitempty"`
	InUse   bool     `json:"in_use"`
	Subnets []string `json:"subnets,omitempty"`
}

func (t *tools) listNetworks(ctx context.Context, _ *mcp.CallToolRequest, in listNetworksIn) (any, error) {
	found, err := arcane.List[types.NetworkSummary](ctx, t.arcane, in.with(map[string]string{"search": in.Search, "inUse": unused(in.Unused)}), "agents", in.id(), "networks")
	return listed(found, err, func(n types.NetworkSummary) networkItem {
		item := networkItem{Name: n.Name, Driver: n.Driver, Project: n.Labels[projectLabel], InUse: n.InUse}
		for _, config := range n.IPAM.Config {
			item.Subnets = append(item.Subnets, config.Subnet)
		}
		return item
	})
}
