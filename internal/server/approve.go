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
	warnings       []string // never cut
	details        []string
	bind           string   // content the answer is only valid for, such as the compose file
	choices        []choice // without "No", which is always the last one; at most 3, and no comma in a label (Hermes)
	several        bool     // the user may pick more than one
}

func (c change) question() string {
	text := oneLine(c.action+" "+c.target, 200) + "?"
	for _, line := range c.warnings {
		text += "\n- WARNING: " + oneLine(line, 300)
	}
	for i, line := range c.details {
		if i == 40 {
			text += fmt.Sprintf("\n- WARNING: %d more lines are NOT SHOWN here", len(c.details)-i)
			break
		}
		text += "\n- " + oneLine(line, 300)
	}
	return text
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
	question := c.question()
	sum := sha256.Sum256(fmt.Appendf(nil, "%s\x00%s\x00%s\x00%s\x00%v", req.Params.Name, req.Params.Arguments, question, c.bind, c.choices))
	digest := base64.RawURLEncoding.EncodeToString(sum[:])

	if answer, ok := req.Params.InputResponses[questionID].(*mcp.ElicitResult); ok && a.redeem(req.Params.RequestState, digest) {
		picked := c.picked(answer)
		slog.Info("approval", "tool", req.Params.Name, "target", c.target, "action", answer.Action, "decision", picked)
		if len(picked) > 0 {
			return picked, nil
		}
		return nil, &pause{&mcp.CallToolResult{Content: []mcp.Content{&mcp.TextContent{
			Text: "The user did not approve this; nothing was changed. Do not try again unless they ask.",
		}}}}
	}

	refusal := "No"
	if c.several {
		refusal = "Nothing"
	}
	var options []*jsonschema.Schema
	for _, option := range append(slices.Clone(c.choices), choice{no, refusal}) {
		value := any(option.value)
		options = append(options, &jsonschema.Schema{Const: &value, Title: option.label})
	}
	// Never a default: some clients count a skipped question with a default as accepted.
	decision := &jsonschema.Schema{Type: "string", Title: "Decision", OneOf: options}
	if c.several {
		one := 1
		decision = &jsonschema.Schema{Type: "array", Title: "Decision", MinItems: &one, Items: &jsonschema.Schema{AnyOf: options}}
	}
	return nil, &pause{&mcp.CallToolResult{
		InputRequests: mcp.InputRequestMap{questionID: &mcp.ElicitParams{
			Mode:    "form",
			Message: question,
			RequestedSchema: &jsonschema.Schema{
				Type:       "object",
				Properties: map[string]*jsonschema.Schema{"decision": decision},
				Required:   []string{"decision"},
			},
		}},
		RequestState: a.issue(digest),
	}}
}

// picked returns the choices the user accepted: none after "No", a dismissed form or an unknown value.
func (c change) picked(answer *mcp.ElicitResult) (picked []string) {
	if answer.Action != "accept" {
		return nil
	}
	values, _ := answer.Content["decision"].([]any)
	if !c.several {
		values = []any{answer.Content["decision"]}
	}
	for _, value := range values {
		if value == no || !slices.ContainsFunc(c.choices, func(option choice) bool { return option.value == value }) {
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
