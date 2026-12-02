// Package agentshub gives OpenCode, Antigravity, Claude Code and Codex one place
// to list, read, rename, delete and continue each other's chats, and one place to
// keep custom AI providers in sync.
//
// The IDE server on the bridge port is never reachable from a mini app (AntiGem
// blocks the app's own local ports). The hub therefore also listens on
// 127.0.0.1:8795, a port that is not AntiGem's, so the Agent Hub mini app and a
// local MCP client can use it. Nothing here is exposed off the phone.
package agentshub

import (
	"context"
	"net"
	"net/http"
	"path/filepath"
	"sync"
	"time"
)

// DefaultPort is the loopback port of the hub's own listener. Mini apps reach it
// with the `localhost` permission; the IDE server's port is blocked for them.
const DefaultPort = 8795

// Manager owns the hub store, the unified chat index and the provider mirror.
type Manager struct {
	HomeDir string

	mu    sync.Mutex
	db    *hubDB
	httpd *http.Server
	stop  chan struct{}
}

// New creates a hub under ~/.antigem_bridge/agents-hub.
func New(homeDir string) *Manager {
	return &Manager{HomeDir: homeDir, stop: make(chan struct{})}
}

func (m *Manager) root() string {
	return filepath.Join(m.HomeDir, ".antigem_bridge", "agents-hub")
}

func (m *Manager) dbPath() string { return filepath.Join(m.root(), "hub.db") }

func (m *Manager) openDB() (*hubDB, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.db != nil {
		return m.db, nil
	}
	db, err := openHubDB(m.dbPath())
	if err != nil {
		return nil, err
	}
	m.db = db
	return db, nil
}

// Start opens the store, mirrors providers once, and serves 127.0.0.1:8795.
// A hub that is already on the port (a previous bridge that was not closed) is
// left alone: the IDE server does not own that process.
func (m *Manager) Start() error {
	if _, err := m.openDB(); err != nil {
		return err
	}
	_ = m.SyncProviders()
	addr := net.JoinHostPort("127.0.0.1", "8795")
	if portOpen(addr) {
		return nil
	}
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		return err
	}
	m.httpd = &http.Server{
		Handler:           http.HandlerFunc(m.ServeHTTP),
		ReadHeaderTimeout: 10 * time.Second,
	}
	go func() {
		_ = m.httpd.Serve(ln)
	}()
	return nil
}

// Stop closes the hub listener and the store.
func (m *Manager) Stop() {
	select {
	case <-m.stop:
	default:
		close(m.stop)
	}
	if m.httpd != nil {
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		_ = m.httpd.Shutdown(ctx)
		cancel()
	}
	m.mu.Lock()
	if m.db != nil {
		_ = m.db.Close()
		m.db = nil
	}
	m.mu.Unlock()
}

func portOpen(addr string) bool {
	conn, err := net.DialTimeout("tcp", addr, 300*time.Millisecond)
	if err != nil {
		return false
	}
	_ = conn.Close()
	return true
}
