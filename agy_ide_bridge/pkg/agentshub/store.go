package agentshub

import (
	"crypto/sha1"
	"database/sql"
	"encoding/hex"
	"fmt"
	"os"
	"path/filepath"
	"time"

	_ "modernc.org/sqlite"
)

// hubDB is the hub's own SQLite store. It only holds things that are not already
// in an agent's own database: shared cross-agent threads and nothing else.
type hubDB struct {
	db *sql.DB
}

func openHubDB(path string) (*hubDB, error) {
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return nil, err
	}
	db, err := sql.Open("sqlite", path)
	if err != nil {
		return nil, err
	}
	// a phone can open the mini app and an agent at the same time
	for _, pragma := range []string{
		"PRAGMA journal_mode=WAL",
		"PRAGMA busy_timeout=5000",
		"PRAGMA foreign_keys=ON",
	} {
		if _, err := db.Exec(pragma); err != nil {
			db.Close()
			return nil, err
		}
	}
	_, err = db.Exec(`
CREATE TABLE IF NOT EXISTS threads (
	id         TEXT PRIMARY KEY,
	title      TEXT NOT NULL,
	created_at INTEGER NOT NULL,
	updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
	id         TEXT PRIMARY KEY,
	thread_id  TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
	agent      TEXT NOT NULL,
	role       TEXT NOT NULL,
	text       TEXT NOT NULL,
	created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread_id, created_at);
`)
	if err != nil {
		db.Close()
		return nil, err
	}
	return &hubDB{db: db}, nil
}

func (h *hubDB) Close() error {
	if h == nil || h.db == nil {
		return nil
	}
	err := h.db.Close()
	h.db = nil
	return err
}

func newID(prefix string) string {
	sum := sha1.Sum([]byte(fmt.Sprintf("%s%d", prefix, time.Now().UnixNano())))
	return prefix + hex.EncodeToString(sum[:8])
}

type Thread struct {
	ID        string `json:"id"`
	Title     string `json:"title"`
	CreatedAt int64  `json:"created_at"`
	UpdatedAt int64  `json:"updated_at"`
	Messages  int64  `json:"messages"`
}

type Message struct {
	ID        string `json:"id"`
	Agent     string `json:"agent"`
	Role      string `json:"role"`
	Text      string `json:"text"`
	CreatedAt int64  `json:"created_at"`
}

func (h *hubDB) threads() []Thread {
	rows, err := h.db.Query(`
SELECT t.id, t.title, t.created_at, t.updated_at,
       (SELECT COUNT(*) FROM messages m WHERE m.thread_id = t.id)
FROM threads t ORDER BY t.updated_at DESC`)
	if err != nil {
		return nil
	}
	defer rows.Close()
	var out []Thread
	for rows.Next() {
		var t Thread
		if err := rows.Scan(&t.ID, &t.Title, &t.CreatedAt, &t.UpdatedAt, &t.Messages); err == nil {
			out = append(out, t)
		}
	}
	return out
}

func (h *hubDB) threadMessages(id string) []Message {
	rows, err := h.db.Query(
		`SELECT id, agent, role, text, created_at FROM messages WHERE thread_id=? ORDER BY created_at, rowid`,
		id,
	)
	if err != nil {
		return nil
	}
	defer rows.Close()
	var out []Message
	for rows.Next() {
		var m Message
		if err := rows.Scan(&m.ID, &m.Agent, &m.Role, &m.Text, &m.CreatedAt); err == nil {
			out = append(out, m)
		}
	}
	return out
}

func (h *hubDB) newThread(title string) Thread {
	t := Thread{
		ID:        newID("thr_"),
		Title:     title,
		CreatedAt: nowMillis(),
		UpdatedAt: nowMillis(),
	}
	_, _ = h.db.Exec(
		`INSERT INTO threads(id,title,created_at,updated_at) VALUES(?,?,?,?)`,
		t.ID, t.Title, t.CreatedAt, t.UpdatedAt,
	)
	return t
}

func (h *hubDB) post(threadID, agent, role, text string) (Message, error) {
	var ok bool
	_ = h.db.QueryRow(`SELECT 1 FROM threads WHERE id=?`, threadID).Scan(&ok)
	if !ok {
		return Message{}, fmt.Errorf("thread not found")
	}
	m := Message{
		ID:        newID("shm_"),
		Agent:     agent,
		Role:      role,
		Text:      text,
		CreatedAt: nowMillis(),
	}
	_, err := h.db.Exec(
		`INSERT INTO messages(id,thread_id,agent,role,text,created_at) VALUES(?,?,?,?,?,?)`,
		m.ID, threadID, m.Agent, m.Role, m.Text, m.CreatedAt,
	)
	if err != nil {
		return Message{}, err
	}
	_, _ = h.db.Exec(`UPDATE threads SET updated_at=? WHERE id=?`, nowMillis(), threadID)
	return m, nil
}

func (h *hubDB) deleteThread(id string) {
	_, _ = h.db.Exec(`DELETE FROM messages WHERE thread_id=?`, id)
	_, _ = h.db.Exec(`DELETE FROM threads WHERE id=?`, id)
}

func (h *hubDB) renameThread(id, title string) {
	_, _ = h.db.Exec(`UPDATE threads SET title=?, updated_at=? WHERE id=?`, title, nowMillis(), id)
}

func nowMillis() int64 { return time.Now().UnixMilli() }
