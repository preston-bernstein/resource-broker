package backend

import (
	"context"
	"testing"
)

func TestSystemctlCmdBuildsFixedArgv(t *testing.T) {
	cmd, err := systemctlCmd(context.Background(), "stop", "vllm.service")
	if err != nil {
		t.Fatalf("systemctlCmd() = %v, want nil", err)
	}
	want := []string{"systemctl", "stop", "vllm.service"}
	if len(cmd.Args) != len(want) {
		t.Fatalf("Args = %v, want %v", cmd.Args, want)
	}
	for i := range want {
		if cmd.Args[i] != want[i] {
			t.Errorf("Args[%d] = %q, want %q", i, cmd.Args[i], want[i])
		}
	}
}

func TestSystemctlCmdRejectsBadInput(t *testing.T) {
	cases := []struct{ verb, unit string }{
		{"restart", "vllm"},
		{"stop", ""},
		{"stop", "-s"},
		{"start", "a b"},
		{"start", "x;rm"},
	}
	for _, c := range cases {
		if _, err := systemctlCmd(context.Background(), c.verb, c.unit); err == nil {
			t.Errorf("systemctlCmd(%q, %q) = nil error, want error", c.verb, c.unit)
		}
	}
}

func TestSystemdUnitControllerRunRefusesOtherVerbs(t *testing.T) {
	ctrl := newSystemdUnitController("vllm")
	if err := ctrl.run(context.Background(), "restart"); err == nil {
		t.Error("run(restart) = nil error, want error")
	}
}
