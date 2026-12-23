package server

import (
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/google/jsonschema-go/jsonschema"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// approver asks the user before a change. There is no other way to run one.
//
// The first call of a tool returns the question; the client asks the user and calls again with the answer
// (MCP 2026-07-28; for older clients the SDK does the same over the older request). In between, the client
// carries a signed state, so an answer only counts for the exact change that was shown, once, for a while.
type approver struct {
	key  []byte
	mu   sync.Mutex
	used map[string]time.Time
}

const (
	approvalTime = 10 * time.Minute
	questionID   = "approval"
	no           = "no"
	more         = "more"
)

func newApprover() *approver {
	key := make([]byte, 32)
	rand.Read(key)
	return &approver{key: key, used: map[string]time.Time{}}
}

type choice struct{ value, label string }

// change is what the user is asked about.
type change struct {
	action, target string
	warnings       []string
	details        []string
	diff           []string // from compose.Diff
	bind           string   // content the answer is only valid for, such as the compose file
	choices        []choice // without "Show more" and "No", which make four at most; no comma in a label (Hermes)
	several        bool     // the user may pick more than one
}

// part is what a question shows at once. Discord cuts a longer one, and with it the warnings.
type part struct {
	text    string
	decides bool // the user can answer: every warning was shown, and all of it if they may pick several things
}

const (
	pageSize = 1600 // of 2000 characters in Discord; the rest is for what the client adds
	maxPages = 8    // clients give up after ten rounds
)

// pages is plain text: many clients show Markdown as it is written.
func (c change) pages() []part {
	var lines []string
	section := func(prefix string, texts []string) {
		if len(texts) > 0 {
			lines = append(lines, "")
		}
		for _, text := range texts {
			lines = append(lines, prefix+oneLine(text, 300))
		}
	}
	section("⚠️ ", c.warnings)
	warned := len(lines)
	section("• ", c.details)
	for i, line := range c.diff {
		if i == 0 || strings.HasPrefix(line, "@ ") {
			lines = append(lines, "")
		}
		body := strings.TrimLeft(line, "+-@ ")
		sign := line[:min(40, len(line)-len(body))] // with the indentation, which has a meaning in YAML
		lines = append(lines, sign+oneLine(body, 200))
	}

	parts, size, place := [][]string{nil}, 0, ""
	for _, line := range lines {
		if strings.HasPrefix(line, "@ ") {
			place = line
		}
		if size += len(line) + 1; size > pageSize {
			parts, size = append(parts, nil), len(line)+1
			if place != "" && place != line {
				again := place + " (continued)"
				parts[len(parts)-1], size = []string{again}, size+len(again)+1
			}
		}
		parts[len(parts)-1] = append(parts[len(parts)-1], line)
	}
	if len(parts) > maxPages {
		missing := len(slices.Concat(parts[maxPages-1:]...))
		parts = append(parts[:maxPages-1], []string{fmt.Sprintf("⚠️ %d more lines are NOT SHOWN: the change is too long. Say no to get it in smaller steps.", missing)})
	}

	title, shown, pages := oneLine(c.action+" "+c.target, 200)+"?", 0, []part{}
	for i, some := range parts {
		shown += len(some)
		text := title + "\n" + strings.Join(some, "\n")
		if len(parts) > 1 {
			text = fmt.Sprintf("%s\n(part %d of %d)\n%s", title, i+1, len(parts), strings.Join(some, "\n"))
		}
		pages = append(pages, part{strings.TrimRight(text, "\n"), shown >= warned && (!c.several || i == len(parts)-1)})
	}
	return pages
}

// oneLine keeps text the model wrote from faking lines of the question.
func oneLine(text string, limit int) string {
	text = strings.Join(strings.Fields(strings.Map(func(r rune) rune {
		if r < ' ' || r >= 0x202a && r <= 0x202e || r >= 0x2066 && r <= 0x2069 || r == 0x2028 || r == 0x2029 {
			return ' '
		}
		return r
	}, text)), " ")
	if runes := []rune(text); len(runes) > limit {
		text = string(runes[:limit]) + "..."
	}
	return text
}

type state struct {
	Nonce   string
	Digest  string
	Expires time.Time
}

// pause ends a call without a result of its own: the user has to be asked first, or said no.
type pause struct{ result *mcp.CallToolResult }

func (*pause) Error() string { return "waiting for the user" }

// ask returns what the user picked, or an error the tool must return as it is.
func (a *approver) ask(req *mcp.CallToolRequest, c change) ([]string, error) {
	if init := req.Session.InitializeParams(); init == nil || init.Capabilities == nil || init.Capabilities.Elicitation == nil {
		return nil, errors.New("this client cannot ask the user for approval (MCP elicitation), so nothing was changed. Do not look for another way; tell the user")
	}
	pages, show := c.pages(), 0
	digest := func(i int) string {
		sum := sha256.Sum256(fmt.Appendf(nil, "%s\x00%s\x00%v\x00%s\x00%v\x00%d", req.Params.Name, req.Params.Arguments, pages, c.bind, c.choices, i))
		return base64.RawURLEncoding.EncodeToString(sum[:])
	}
	if answer, ok := req.Params.InputResponses[questionID].(*mcp.ElicitResult); ok {
		for i := range pages {
			if !a.redeem(req.Params.RequestState, digest(i)) {
				continue
			}
			picked := c.picked(answer, pages[i].decides)
			if i+1 < len(pages) && slices.Equal(picked, []string{more}) {
				show = i + 1
				break
			}
			slog.Info("approval", "tool", req.Params.Name, "target", c.target, "action", answer.Action, "decision", picked)
			if len(picked) > 0 && picked[0] != more {
				return picked, nil
			}
			return nil, &pause{&mcp.CallToolResult{Content: []mcp.Content{&mcp.TextContent{
				Text: "The user did not approve this; nothing was changed. Do not try again unless they ask.",
			}}}}
		}
	}

	var offered []choice
	if pages[show].decides {
		offered = slices.Clone(c.choices)
	}
	if show+1 < len(pages) {
		offered = append(offered, choice{more, "Show more"})
	}
	several := c.several && pages[show].decides
	if several {
		offered = append(offered, choice{no, "Nothing"})
	} else {
		offered = append(offered, choice{no, "No"})
	}
	var options []*jsonschema.Schema
	for _, option := range offered {
		value := any(option.value)
		options = append(options, &jsonschema.Schema{Const: &value, Title: option.label})
	}
	// Never a default: some clients count a skipped question with a default as accepted.
	decision := &jsonschema.Schema{Type: "string", Title: "Decision", OneOf: options}
	if several {
		one := 1
		decision = &jsonschema.Schema{Type: "array", Title: "Decision", MinItems: &one, Items: &jsonschema.Schema{AnyOf: options}}
	}
	return nil, &pause{&mcp.CallToolResult{
		InputRequests: mcp.InputRequestMap{questionID: &mcp.ElicitParams{
			Mode:    "form",
			Message: pages[show].text,
			RequestedSchema: &jsonschema.Schema{
				Type:       "object",
				Properties: map[string]*jsonschema.Schema{"decision": decision},
				Required:   []string{"decision"},
			},
		}},
		RequestState: a.issue(digest(show)),
	}}
}

// picked returns the choices the user accepted: none after "No", a dismissed form or a value that was not offered.
func (c change) picked(answer *mcp.ElicitResult, decides bool) (picked []string) {
	if answer.Action != "accept" {
		return nil
	}
	values, _ := answer.Content["decision"].([]any)
	if !c.several || !decides {
		values = []any{answer.Content["decision"]}
	}
	for _, value := range values {
		if value == more {
			return []string{more}
		}
		if !decides || !slices.ContainsFunc(c.choices, func(option choice) bool { return option.value == value }) {
			return nil
		}
		picked = append(picked, value.(string))
	}
	return picked
}

func (a *approver) sign(payload string) string {
	mac := hmac.New(sha256.New, a.key)
	mac.Write([]byte(payload))
	return base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
}

func (a *approver) issue(digest string) string {
	raw, _ := json.Marshal(state{rand.Text(), digest, time.Now().Add(approvalTime)})
	payload := base64.RawURLEncoding.EncodeToString(raw)
	return payload + "." + a.sign(payload)
}

// redeem reports whether the state was issued here for this very change, is still valid, and was not used before.
func (a *approver) redeem(token, digest string) bool {
	payload, signature, _ := strings.Cut(token, ".")
	var s state
	raw, err := base64.RawURLEncoding.DecodeString(payload)
	if err != nil || !hmac.Equal([]byte(signature), []byte(a.sign(payload))) || json.Unmarshal(raw, &s) != nil {
		return false
	}
	now := time.Now()
	if s.Digest != digest || now.After(s.Expires) {
		return false
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	for nonce, expires := range a.used {
		if now.After(expires) {
			delete(a.used, nonce)
		}
	}
	if _, again := a.used[s.Nonce]; again {
		return false
	}
	a.used[s.Nonce] = s.Expires
	return true
}
