package broker_test

import (
	"bytes"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

// fetchedGates maps each stack pack the pinned gate bundle runs to its `scripts/gates.sh run` gate name.
var fetchedGates = map[string]string{
	"core":            "core",
	"layout":          "layout",
	"repo-governance": "repo-governance",
	"supply-chain":    "supply-chain",
	"writing":         "writing",
	"github-actions":  "gha",
	"go":              "go",
	"logging":         "logging",
	"shell":           "shell",
}

// localScripts maps each pack the bundle does not ship to the script that stays in this repo.
var localScripts = map[string]string{
	"git-workflow": "git-workflow-validate.sh",
	"core-logic":   "core-logic-validate.sh",
}

// gatesRunBy lists the gates named on `scripts/gates.sh run` lines of a file.
func gatesRunBy(text string) map[string]bool {
	found := map[string]bool{}
	for _, m := range regexp.MustCompile(`scripts/gates\.sh"? run ([a-z -]+)`).FindAllStringSubmatch(text, -1) {
		for _, gate := range strings.Fields(m[1]) {
			found[gate] = true
		}
	}
	return found
}

func readFromRoot(t *testing.T, rel string) string {
	t.Helper()
	b, err := fs.ReadFile(os.DirFS(".."), rel)
	if err != nil {
		t.Fatalf("read %s: %v", rel, err)
	}
	return string(b)
}

func TestThePinIsAFullCommitSHA(t *testing.T) {
	if !regexp.MustCompile(`(?m)^GATES_SHA=[0-9a-f]{40}$`).MatchString(readFromRoot(t, ".gates-pin")) {
		t.Error(".gates-pin needs GATES_SHA=<40-character commit SHA>")
	}
	if _, err := os.Stat(filepath.Join("..", "scripts", "gates.sh")); err != nil {
		t.Error("scripts/gates.sh is missing")
	}
}

func TestEveryFetchedPackRunsInHookAndCI(t *testing.T) {
	gates := map[string]string{
		"pre-commit hook": readFromRoot(t, ".githooks/pre-commit"),
		"ci workflow":     readFromRoot(t, ".github/workflows/ci.yml"),
	}
	for pack, gate := range fetchedGates {
		if _, err := os.Stat(filepath.Join("..", "scripts", gate+"-validate.sh")); err == nil {
			t.Errorf("%s pack: scripts/%s-validate.sh is a copy of a fetched gate: delete it", pack, gate)
		}
		for name, text := range gates {
			if !gatesRunBy(text)[gate] {
				t.Errorf("%s has no `scripts/gates.sh run %s` (%s pack)", name, gate, pack)
			}
		}
	}
}

func TestEveryLocalPackHasAStepInHookAndCI(t *testing.T) {
	gates := map[string]string{
		"pre-commit hook": readFromRoot(t, ".githooks/pre-commit"),
		"ci workflow":     readFromRoot(t, ".github/workflows/ci.yml"),
	}
	for pack, script := range localScripts {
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
		_, fetched := fetchedGates[pack]
		_, local := localScripts[pack]
		if !fetched && !local {
			t.Errorf("pack %s is in use but has no entry in fetchedGates or localScripts", pack)
		}
	}
}
