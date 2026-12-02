package agentshub

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
)

func expandTilde(home, s string) string {
	if s == "~" {
		return home
	}
	if strings.HasPrefix(s, "~/") {
		return filepath.Join(home, strings.TrimPrefix(s, "~"))
	}
	return s
}

func (m *Manager) runCmd(name string, args ...string) (string, error) {
	name = expandTilde(m.HomeDir, name)
	expanded := make([]string, 0, len(args))
	for _, a := range args {
		expanded = append(expanded, expandTilde(m.HomeDir, a))
	}
	cmd := exec.Command(name, expanded...)
	cmd.Env = os.Environ()
	out, err := cmd.CombinedOutput()
	if err != nil {
		return string(out), fmt.Errorf("%s %s: %v %s", name, strings.Join(args, " "), err, lastRunes(string(out), 200))
	}
	return string(out), nil
}

func fileExists(path string) bool {
	fi, err := os.Stat(path)
	return err == nil && !fi.IsDir()
}
