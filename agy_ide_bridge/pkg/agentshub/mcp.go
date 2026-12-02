package agentshub

import (
	"encoding/json"
	"net/http"
)

// serveMCP is a small MCP streamable HTTP server (JSON-RPC over POST /mcp).
// OpenCode and Antigravity both speak remote MCP, so an agent can list the
// other agents' chats without leaving its own UI.
//
// Only tools are exposed; no resources and no prompts.
func (m *Manager) serveMCP(w http.ResponseWriter, r *http.Request) {
	if r.Method == http.MethodOptions {
		w.WriteHeader(http.StatusOK)
		return
	}
	if r.Method != http.MethodPost {
		httpJSON(w, http.StatusMethodNotAllowed, map[string]interface{}{"error": "use POST"})
		return
	}
	var req struct {
		JSONRPC string          `json:"jsonrpc"`
		ID      json.RawMessage `json:"id"`
		Method  string          `json:"method"`
		Params  struct {
			Name      string          `json:"name"`
			Arguments json.RawMessage `json:"arguments"`
		} `json:"params"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		httpJSON(w, http.StatusBadRequest, map[string]interface{}{
			"jsonrpc": "2.0", "id": nil,
			"error": map[string]interface{}{"code": -32700, "message": "parse error"},
		})
		return
	}
	switch req.Method {
	case "initialize":
		httpJSON(w, http.StatusOK, map[string]interface{}{
			"jsonrpc": "2.0",
			"id":      req.ID,
			"result": map[string]interface{}{
				"protocolVersion": "2025-03-26",
				"capabilities":    map[string]interface{}{"tools": map[string]interface{}{}},
				"serverInfo":      map[string]interface{}{"name": "agent-hub", "version": "1.0.0"},
				"instructions": "Unified chats of OpenCode, Antigravity, Claude Code and shared threads, " +
					"plus custom AI providers. Use hub_chats_list when the user asks about other agents' chats.",
			},
		})
	case "notifications/initialized", "notifications/cancelled":
		// notifications have no reply
		w.WriteHeader(http.StatusAccepted)
	case "ping":
		httpJSON(w, http.StatusOK, map[string]interface{}{"jsonrpc": "2.0", "id": req.ID, "result": map[string]string{}})
	case "tools/list":
		httpJSON(w, http.StatusOK, map[string]interface{}{
			"jsonrpc": "2.0",
			"id":      req.ID,
			"result":  map[string]interface{}{"tools": mcpTools()},
		})
	case "tools/call":
		var args map[string]interface{}
		if len(req.Params.Arguments) > 0 {
			_ = json.Unmarshal(req.Params.Arguments, &args)
		}
		text := m.mcpCall(req.Params.Name, args)
		httpJSON(w, http.StatusOK, map[string]interface{}{
			"jsonrpc": "2.0",
			"id":      req.ID,
			"result": map[string]interface{}{
				"content": []map[string]interface{}{{"type": "text", "text": text}},
				"isError": false,
			},
		})
	default:
		httpJSON(w, http.StatusOK, map[string]interface{}{
			"jsonrpc": "2.0",
			"id":      req.ID,
			"error":   map[string]interface{}{"code": -32601, "message": "unknown method " + req.Method},
		})
	}
}

type mcpTool struct {
	Name        string                 `json:"name"`
	Description string                 `json:"description"`
	InputSchema map[string]interface{} `json:"inputSchema"`
}

func mcpTools() []mcpTool {
	return []mcpTool{
		{
			Name:        "hub_chats_list",
			Description: "List chats from OpenCode, Antigravity, Claude Code and shared hub threads.",
			InputSchema: map[string]interface{}{
				"type": "object",
				"properties": map[string]interface{}{
					"agent": map[string]interface{}{
						"type": "string",
						"enum": []string{"all", "opencode", "antigravity", "claude", "shared"},
					},
					"q": map[string]interface{}{"type": "string"},
				},
			},
		},
		{
			Name:        "hub_chats_read",
			Description: "Read a full chat transcript from another agent or a shared thread.",
			InputSchema: map[string]interface{}{
				"type":       "object",
				"required":   []string{"agent", "id"},
				"properties": map[string]interface{}{
					"agent": map[string]interface{}{
						"type": "string",
						"enum": []string{"opencode", "antigravity", "claude", "shared"},
					},
					"id": map[string]interface{}{"type": "string"},
				},
			},
		},
		{
			Name:        "hub_chats_search",
			Description: "Search message text across the hub.",
			InputSchema: map[string]interface{}{
				"type":       "object",
				"required":   []string{"q"},
				"properties": map[string]interface{}{"q": map[string]interface{}{"type": "string"}},
			},
		},
		{
			Name:        "hub_shared_post",
			Description: "Append a message to a shared cross-agent thread (creates it when thread_id is blank).",
			InputSchema: map[string]interface{}{
				"type": "object",
				"properties": map[string]interface{}{
					"thread_id": map[string]interface{}{"type": "string"},
					"agent":     map[string]interface{}{"type": "string"},
					"role":      map[string]interface{}{"type": "string"},
					"text":      map[string]interface{}{"type": "string"},
					"title":     map[string]interface{}{"type": "string"},
				},
			},
		},
		{
			Name:        "hub_providers_list",
			Description: "List custom AI providers kept in sync across OpenCode, Codex and Claude Code.",
			InputSchema: map[string]interface{}{"type": "object", "properties": map[string]interface{}{}},
		},
		{
			Name:        "hub_providers_sync",
			Description: "Re-read every agent's custom providers and write the union back to all of them.",
			InputSchema: map[string]interface{}{"type": "object", "properties": map[string]interface{}{}},
		},
	}
}

func (m *Manager) mcpCall(name string, args map[string]interface{}) string {
	switch name {
	case "hub_chats_list":
		agent, _ := args["agent"].(string)
		q, _ := args["q"].(string)
		return mustJSON(map[string]interface{}{"chats": m.Chats(agent, q, 80)})
	case "hub_chats_read":
		agent, _ := args["agent"].(string)
		id, _ := args["id"].(string)
		data, err := m.Read(agent, id)
		if err != nil {
			return "error: " + err.Error()
		}
		return mustJSON(data)
	case "hub_chats_search":
		q, _ := args["q"].(string)
		return mustJSON(map[string]interface{}{"hits": m.Search(q, "all", 40)})
	case "hub_shared_post":
		text, _ := args["text"].(string)
		threadID, _ := args["thread_id"].(string)
		agent, _ := args["agent"].(string)
		role, _ := args["role"].(string)
		if agent == "" {
			agent = "opencode"
		}
		if role == "" {
			role = "assistant"
		}
		if threadID == "" {
			title, _ := args["title"].(string)
			if title == "" {
				title = "Shared with " + agent
			}
			t := m.SharedNew(title)
			threadID = t.ID
		}
		msg, err := m.SharedPost(threadID, agent, role, text)
		if err != nil {
			return "error: " + err.Error()
		}
		return mustJSON(map[string]interface{}{
			"ok": true, "thread_id": threadID, "message": msg,
			"note": "The other agent sees this thread with hub_chats_list agent=shared.",
		})
	case "hub_providers_list":
		return mustJSON(map[string]interface{}{"providers": m.Providers()})
	case "hub_providers_sync":
		return mustJSON(m.SyncProviders())
	}
	return "unknown tool " + name
}
