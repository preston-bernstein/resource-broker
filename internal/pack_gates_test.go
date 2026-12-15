package broker_test

import (
	"bytes"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// packScripts maps each stack pack this repo uses to the script its gate step runs. preflight.py lists the packs.
// git-workflow is not wired yet: its check does not run on push events until agent-config ships the fix after 1.2.2.
var packScripts = map[string]string{
	"core":            "core-validate.sh",
	"core-logic":      "core-logic-validate.sh",
	"layout":          "layout-validate.sh",
	"repo-governance": "repo-governance-validate.sh",
	"supply-chain":    "supply-chain-validate.sh",
	"writing":         "writing-validate.sh",
	"github-actions":  "gha-validate.sh",
	"go":              "go-validate.sh",
	"logging":         "logging-check.py",
	"shell":           "shell-validate.sh",
}

var notWiredPacks = map[string]bool{
	"git-workflow":    true,
	"javascript-node": true,
}

func readFromRoot(t *testing.T, rel string) string {
	t.Helper()
	b, err := fs.ReadFile(os.DirFS(".."), rel)
	if err != nil {
		t.Fatalf("read %s: %v", rel, err)
	}
	return string(b)
}

func TestEveryWiredPackHasAStepInHookAndCI(t *testing.T) {
	gates := map[string]string{
		"pre-commit hook": readFromRoot(t, ".githooks/pre-commit"),
		"ci workflow":     readFromRoot(t, ".github/workflows/ci.yml"),
	}
	for pack, script := range packScripts {
		if _, err := os.Stat(filepath.Join("..", "scripts", script)); err != nil {
			t.Errorf("%s pack: scripts/%s is missing", pack, script)
		}
		for name, text := range gates {
			if !strings.Contains(text, "scripts/"+script) {
				t.Errorf("%s has no step for the %s pack (scripts/%s)", name, pack, script)
			}
		}
	}
}

// The preflight check needs the agent-config checkout, so it runs on the dev machine and not on the CI runner.
func TestEveryPackPreflightListsIsCovered(t *testing.T) {
	home, err := os.UserHomeDir()
	if err != nil {
		t.Skip("no home directory")
	}
	preflight := filepath.Join(home, "dev/agent-config/skills/stack-grounding/scripts/preflight.py")
	if _, err := os.Stat(preflight); err != nil {
		t.Skip("agent-config checkout not present")
	}
	// A constant command line: the path comes from $HOME inside the shell, never from a Go variable.
	cmd := exec.CommandContext(t.Context(), "sh", "-c", `python3 "$HOME/dev/agent-config/skills/stack-grounding/scripts/preflight.py" . --packs`)
	cmd.Dir = ".."
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	out, err := cmd.Output()
	if err != nil {
		t.Fatalf("preflight: %v: %s", err, stderr.String())
	}
	for _, line := range strings.Fields(string(out)) {
		if !strings.HasSuffix(line, "/pack.yaml") {
			continue
		}
		pack := filepath.Base(filepath.Dir(line))
		if _, wired := packScripts[pack]; !wired && !notWiredPacks[pack] {
			t.Errorf("pack %s is in use but has no entry in packScripts", pack)
		}
	}
}
