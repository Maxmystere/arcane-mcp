package compose

import (
	"context"
	"fmt"
	"io"
	"maps"
	"path"
	"path/filepath"
	"regexp"
	"slices"
	"sort"
	"strings"

	"github.com/compose-spec/compose-go/v2/loader"
	"github.com/compose-spec/compose-go/v2/template"
	"github.com/compose-spec/compose-go/v2/types"
	"github.com/sirupsen/logrus"
)

func init() { logrus.SetOutput(io.Discard) } // compose-go logs unset variables; Check reports them

// Report is what a person should know before the project runs.
type Report struct {
	Services []string // "web: nginx:1.27, ports 8080->80"
	Warnings []string // what Arcane deploys without a word
	Waiting  []string // variables that still hold the placeholder
}

// Router is a Traefik router another container already defines.
type Router struct{ Name, Rule, Owner string }

var routerLabel = regexp.MustCompile(`^traefik\.http\.routers\.([^.]+)\.rule$`)

// Routers reads the Traefik routers out of container labels.
func Routers(labels map[string]string, owner string) (found []Router) {
	for label, rule := range labels {
		if m := routerLabel.FindStringSubmatch(label); m != nil {
			found = append(found, Router{m[1], rule, owner})
		}
	}
	return found
}

// Check loads the file as Arcane will and reports what Arcane does not mention.
// An error is a file Arcane would refuse too; it carries compose's own words, never a value.
// files are the compose file and, if there is one, its override file.
func Check(ctx context.Context, name string, files []string, env, globals map[string]string, taken []Router) (Report, error) {
	var report Report
	known := types.Mapping{}
	for key, value := range globals {
		known[key] = value
	}
	for key, value := range env {
		known[key] = value
		if strings.Contains(value, Placeholder) {
			report.Waiting = append(report.Waiting, key)
		}
	}
	sources, included, unset := []types.ConfigFile{}, false, []string{}
	for i, text := range files {
		var raw map[string]any
		if err := parse(text, &raw); err != nil {
			return report, fmt.Errorf("the compose file is not valid YAML: %w", err)
		}
		sources = append(sources, types.ConfigFile{Filename: fmt.Sprintf("compose%d.yaml", i), Content: []byte(text)})
		included = included || raw["include"] != nil
		if strings.Contains(fmt.Sprint(raw), Placeholder) {
			report.Waiting = append(report.Waiting, "a "+Placeholder+" written in the compose file")
		}
		for key, variable := range template.ExtractVariables(raw, template.DefaultPattern) {
			_, set := known[key]
			if !set && !variable.Required && variable.DefaultValue == "" && variable.PresenceValue == "" && !strings.Contains(text, "${"+key+":-") && !strings.Contains(text, "${"+key+"-") {
				unset = append(unset, key)
			}
		}
	}

	project, err := loader.LoadWithContext(ctx, types.ConfigDetails{
		WorkingDir:  own,
		ConfigFiles: sources,
		Environment: known,
	}, func(o *loader.Options) {
		o.SetProjectName(loader.NormalizeProjectName(name), true)
		// Nothing may be read from the machine this server runs on.
		o.SkipInclude, o.SkipExtends, o.SkipResolveEnvironment, o.SkipResolveLabels = true, true, true, true
	})
	if err != nil {
		return report, fmt.Errorf("the compose file does not load: %s", HideValues(err.Error(), known))
	}

	if included {
		report.Warnings = append(report.Warnings, "It includes other compose files, which were not checked.")
	}
	for _, service := range project.AllServices() {
		line := service.Name + ": " + service.Image
		if service.Build != nil {
			line += " (built here)"
		}
		if len(service.Profiles) > 0 {
			line += " (only with the profile " + strings.Join(service.Profiles, " or ") + ")"
		}
		for _, port := range service.Ports {
			line += fmt.Sprintf(", port %s->%d", port.Published, port.Target)
		}
		report.Services = append(report.Services, line)
		for _, danger := range dangers(service) {
			report.Warnings = append(report.Warnings, fmt.Sprintf("%.60s %s.", service.Name, danger))
		}
		for _, mine := range Routers(service.Labels, "") {
			for _, other := range taken {
				if mine.Name == other.Name || spaceless(mine.Rule) == spaceless(other.Rule) {
					report.Warnings = append(report.Warnings, fmt.Sprintf("Traefik router %.60s with %.120s is already used by %s (router %s).", mine.Name, mine.Rule, other.Owner, other.Name))
				}
			}
		}
	}
	mounts := map[string]string{}
	for key, volume := range project.Volumes {
		mounts["Volume "+key] = volume.DriverOpts["device"]
		if strings.Contains(volume.DriverOpts["o"], "dir=/") {
			report.Warnings = append(report.Warnings, fmt.Sprintf("Volume %.60s shows host folders (%.120s).", key, volume.DriverOpts["o"]))
		}
	}
	for key, config := range project.Configs {
		mounts["Config "+key] = slashed(config.File)
	}
	for key, secret := range project.Secrets {
		mounts["Secret "+key] = slashed(secret.File)
	}
	for key, source := range mounts {
		if sensitive(source) {
			report.Warnings = append(report.Warnings, fmt.Sprintf("%.60s is %s.", key, onHost(source)))
		}
	}
	sort.Strings(report.Services)
	sort.Strings(report.Warnings)
	sort.Strings(report.Waiting)
	report.Warnings = slices.Compact(report.Warnings)
	if len(unset) > 0 {
		sort.Strings(unset)
		unset = slices.Compact(unset)
		report.Warnings = append(report.Warnings, "Not set anywhere, so empty: "+strings.Join(unset, ", ")+".")
	}
	for _, lines := range [][]string{report.Services, report.Warnings} {
		for i := range lines {
			lines[i] = hideKnown(lines[i], known) // ${DB_PASSWORD} may stand anywhere, even in an image name
		}
	}
	return report, nil
}

func spaceless(rule string) string {
	return strings.ToLower(strings.NewReplacer(" ", "", `"`, "`").Replace(rule))
}

// dangers lists the settings that give a service power over the host.
func dangers(s types.ServiceConfig) (found []string) {
	found = powers(s.ContainerSpec)
	for _, hook := range s.PreStart {
		for _, danger := range powers(hook.ContainerSpec) {
			found = append(found, "has a pre_start hook that "+danger)
		}
	}
	for _, hook := range slices.Concat(s.PostStart, s.PreStop) {
		if hook.Privileged {
			found = append(found, "runs a privileged hook: full control of the host")
		}
	}
	if s.Provider != nil {
		found = append(found, "runs the program "+s.Provider.Type+" next to Arcane")
	}
	if s.Extends != nil {
		found = append(found, "extends another file, which was not checked")
	}
	if b := s.Build; b != nil {
		if b.Privileged || b.Network == "host" || len(b.Entitlements) > 0 {
			found = append(found, "is built with extra rights on the host")
		}
		for _, folder := range append(slices.Sorted(maps.Values(b.AdditionalContexts)), b.Context) {
			if folder = slashed(folder); sensitive(folder) {
				found = append(found, "is built from "+onHost(folder))
			}
		}
	}
	return found
}

func powers(s types.ContainerSpec) (found []string) {
	if s.Privileged {
		found = append(found, "runs privileged: full control of the host")
	}
	if s.UseAPISocket {
		found = append(found, "gets the Docker socket: full control of the host")
	}
	for setting, value := range map[string]string{"network": s.NetworkMode, "pid": s.Pid, "ipc": s.Ipc, "user": s.UserNSMode, "cgroup": s.Cgroup, "uts": s.Uts} {
		if value == "host" {
			found = append(found, "shares the host's "+setting+" namespace")
		} else if other, ok := strings.CutPrefix(value, "container:"); ok {
			found = append(found, "shares the "+setting+" namespace of the container "+other)
		}
	}
	for _, from := range s.VolumesFrom {
		if other, ok := strings.CutPrefix(from, "container:"); ok {
			found = append(found, "gets all volumes of the container "+other)
		}
	}
	for _, rule := range s.DeviceCgroupRules {
		found = append(found, "may use host devices ("+rule+")")
	}
	for _, file := range s.EnvFiles {
		if file.Path = slashed(file.Path); sensitive(file.Path) {
			found = append(found, "reads variables from "+onHost(file.Path))
		}
	}
	for _, capability := range s.CapAdd {
		switch strings.TrimPrefix(strings.ToUpper(capability), "CAP_") {
		case "ALL", "SYS_ADMIN", "SYS_MODULE", "SYS_PTRACE", "SYS_RAWIO", "DAC_READ_SEARCH", "NET_ADMIN", "BPF":
			found = append(found, "gets the capability "+capability)
		}
	}
	for _, option := range s.SecurityOpt {
		if strings.Contains(option, "unconfined") || strings.Contains(option, "disable") {
			found = append(found, "turns off a protection ("+option+")")
		}
	}
	for _, device := range s.Devices {
		found = append(found, "uses the host device "+device.Source)
	}
	for _, volume := range s.Volumes {
		if volume.Type != "bind" {
			continue
		}
		volume.Source = slashed(volume.Source)
		if strings.HasSuffix(volume.Source, "docker.sock") || strings.HasSuffix(volume.Source, "podman.sock") {
			found = append(found, "mounts the Docker socket: full control of the host")
		} else if sensitive(volume.Source) {
			found = append(found, "mounts "+onHost(volume.Source))
		}
	}
	return found
}

// own stands for the project's folder, deep enough that "../x" stays recognizable.
const (
	outside = "/project-parent"
	own     = outside + "/1/2/3/4/5/6/7/8"
)

// slashed undoes what compose-go makes of a path when this server runs on Windows.
func slashed(file string) string {
	return filepath.ToSlash(strings.TrimPrefix(file, filepath.VolumeName(file)))
}

func onHost(source string) string {
	if source == outside || strings.HasPrefix(source, outside+"/") {
		return "a path outside the project's folder (../" + path.Base(source) + ")"
	}
	return "the host path " + source
}

func sensitive(folder string) bool {
	if !path.IsAbs(folder) {
		return false
	}
	folder = path.Clean(folder)
	if folder == outside || strings.HasPrefix(folder, outside+"/") {
		return !strings.HasPrefix(folder+"/", own+"/")
	}
	for _, root := range []string{"/etc", "/root", "/boot", "/dev", "/proc", "/sys", "/run", "/var/run", "/var/lib/docker", "/var/spool", "/usr", "/bin", "/sbin", "/lib", "/lib64"} {
		if folder == root || strings.HasPrefix(folder, root+"/") {
			return folder != "/etc/localtime" && folder != "/etc/timezone"
		}
	}
	if parts := strings.Split(folder, "/"); parts[1] == "home" { // /home/me/app is fine, /home/me and /home/me/.ssh are not
		return len(parts) < 4 || strings.HasPrefix(parts[3], ".")
	}
	return folder == "/" || folder == "/var" || folder == "/var/lib"
}

// NormalName is the name as compose would write it.
func NormalName(name string) string { return loader.NormalizeProjectName(name) }
