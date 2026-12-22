package cli

import (
	"strings"
	"testing"
)

func TestATokenIsNeverReadFromAConsoleOrTerminalWhereItWouldShow(t *testing.T) {
	f := newFake(t)
	e := newEnv(t, f)
	delete(e.vars, "PHAEMOS_TOKEN")
	e.inConsole = true
	e.stdin = tokRead + "\n"
	_, errs, code := e.run("auth", "login")
	// the refusal names this system's own way to pipe the token
	if code != ExitUsage || !strings.Contains(errs, pipeExample) {
		t.Fatalf("%d %s", code, errs)
	}
	// /dev/null gets the same refusal (RealIO marks any character device), so it must not say a terminal is there
	if !strings.Contains(errs, "standard input is a console, a terminal or another device") {
		t.Fatalf("the refusal does not fit a device nobody types at: %s", errs)
	}
	if strings.Contains(errs, tokRead) {
		t.Fatal("the token was echoed in the error")
	}
	// piped input (no console) is still read
	e.inConsole = false
	if _, errs, code := e.run("auth", "login"); code != 0 {
		t.Fatalf("piped login failed: %d %s", code, errs)
	}
}

func TestAMinttyTerminalPipeIsToldFromAnyOtherPipe(t *testing.T) {
	cases := map[string]bool{
		`\msys-1888ae32e00d56aa-pty0-from-master`:                  true,
		`\cygwin-e022582115c10879-pty12-to-master`:                 true,
		`\msys-1888ae32e00d56aa-pty0-from-master-nat`:              true,
		`\Device\NamedPipe\msys-1888ae32e00d56aa-pty1-from-master`: true,
		// a pipe between two programs in the same window is not a terminal
		`\msys-1888ae32e00d56aa-15420-pipe-nt-0x0000000000000016`: false,
		`\cygwin-e022582115c10879-pty0-from-slave`:                false,
		`\cygwin-e022582115c10879-cons0-from-master`:              false,
		`\msys-1888ae32e00d56aa-pty0-through-master`:              false,
		`\msys--pty0-from-master`:                                 false,
		`\other-1888ae32e00d56aa-pty0-from-master`:                false,
		`\msys-1888ae32e00d56aa-pty0-from`:                        false,
		`\Device\NamedPipe\something-else`:                        false,
		"":                                                        false,
	}
	for name, want := range cases {
		if got := isMinttyPipeName(name); got != want {
			t.Errorf("isMinttyPipeName(%q) = %v, want %v", name, got, want)
		}
	}
}
