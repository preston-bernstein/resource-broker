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
	"git-workflow":    "git-workflow",
	"core-logic":      "core-logic",
}

func readFromRoot(t *testing.T, rel string) string {
	t.Helper()
	b, err := fs.ReadFile(os.DirFS(".."), rel)
	if err != nil {
		t.Fatalf("read %s: %v", rel, err)
	}
	return string(b)
}

var (
	pinPattern      = regexp.MustCompile(`(?m)^GATES_SHA=([0-9a-f]{40})$`)
	reusablePattern = regexp.MustCompile(`uses:\s*preston-bernstein/ci-workflows/\.github/workflows/gates\.yml@([0-9a-f]{40})\b`)
	hookPattern     = regexp.MustCompile(`scripts/gates\.sh"? run --matching\b`)
)

func pinnedSHA(t *testing.T) string {
	t.Helper()
	m := pinPattern.FindStringSubmatch(readFromRoot(t, ".gates-pin"))
	if m == nil {
		t.Fatal(".gates-pin needs GATES_SHA=<40-character commit SHA>")
	}
	return m[1]
}

func TestTheGateRunnerIsPresent(t *testing.T) {
	pinnedSHA(t)
	if _, err := os.Stat(filepath.Join("..", "scripts", "gates.sh")); err != nil {
		t.Error("scripts/gates.sh is missing")
	}
}

func TestTheHookRunsEveryMatchingGate(t *testing.T) {
	if !hookPattern.MatchString(readFromRoot(t, ".githooks/pre-commit")) {
		t.Error("the pre-commit hook does not run `gates.sh run --matching`")
	}
}

func TestCICallsTheReusableGatesWorkflowAtThePinnedCommit(t *testing.T) {
	pinned := pinnedSHA(t)
	found := 0
	for _, workflow := range []string{"gates.yml", "ci.yml"} {
		for _, m := range reusablePattern.FindAllStringSubmatch(readFromRoot(t, ".github/workflows/"+workflow), -1) {
			found++
			if m[1] != pinned {
				t.Errorf("%s pins %s, but .gates-pin says %s", workflow, m[1], pinned)
			}
		}
	}
	if found == 0 {
		t.Error("no workflow calls ci-workflows/.github/workflows/gates.yml")
	}
}

func TestNoCopiedGateScriptRemains(t *testing.T) {
	for _, gate := range fetchedGates {
		if _, err := os.Stat(filepath.Join("..", "scripts", gate+"-validate.sh")); err == nil {
			t.Errorf("scripts/%s-validate.sh is a stale copy: the bundle supplies it", gate)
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
		if _, fetched := fetchedGates[pack]; !fetched {
			t.Errorf("pack %s is in use but has no entry in fetchedGates", pack)
		}
	}
}
