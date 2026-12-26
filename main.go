// Command arcane-mcp serves Arcane to AI agents over MCP.
package main

import (
	"context"
	"errors"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"github.com/Maxmystere/arcane-mcp/internal/arcane"
	"github.com/Maxmystere/arcane-mcp/internal/server"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

var version = "3.3.2"

func main() {
	slog.SetDefault(slog.New(slog.NewJSONHandler(os.Stderr, nil))) // standard output belongs to MCP
	do := run
	if len(os.Args) == 2 && os.Args[1] == "health" {
		do = health
	}
	if err := do(); err != nil {
		slog.Error("stopped", "error", err)
		os.Exit(1)
	}
}

func run() error {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	base, err := setting("ARCANE_BASE_URL")
	if err != nil {
		return err
	}
	key, err := setting("ARCANE_API_KEY")
	if err != nil {
		return err
	}
	s := server.New(arcane.New(base, key), version)
	address := os.Getenv("ARCANE_MCP_LISTEN") // such as :8000
	if address == "" {
		return s.Run(ctx, &mcp.StdioTransport{})
	}
	token, err := setting("ARCANE_MCP_HTTP_TOKEN")
	if err != nil {
		return err
	}
	handler, err := server.Handler(s, token)
	if err != nil {
		return err
	}
	web := &http.Server{Addr: address, Handler: handler, ReadHeaderTimeout: 10 * time.Second}
	go func() {
		<-ctx.Done()
		_ = web.Close()
	}()
	slog.Info("listening", "address", address, "path", "/mcp", "version", version)
	if err := web.ListenAndServe(); err != http.ErrServerClosed {
		return err
	}
	return nil
}

// health asks the running server whether it answers: the image has no shell or curl for its health check.
func health() error {
	_, port, err := net.SplitHostPort(os.Getenv("ARCANE_MCP_LISTEN"))
	if err != nil {
		return err
	}
	client := http.Client{Timeout: 3 * time.Second}
	answer, err := client.Get("http://" + net.JoinHostPort("127.0.0.1", port) + "/healthz")
	if err != nil {
		return err
	}
	defer answer.Body.Close()
	if answer.StatusCode != http.StatusOK {
		return errors.New(answer.Status)
	}
	return nil
}

// setting reads NAME, or the file NAME_FILE names.
func setting(name string) (string, error) {
	value := os.Getenv(name)
	if file := os.Getenv(name + "_FILE"); value == "" && file != "" {
		raw, err := os.ReadFile(file)
		if err != nil {
			return "", err
		}
		value = strings.TrimSpace(string(raw))
	}
	if value == "" {
		return "", &missing{name}
	}
	return value, nil
}

type missing struct{ name string }

func (m *missing) Error() string { return m.name + " (or " + m.name + "_FILE) is not set" }
