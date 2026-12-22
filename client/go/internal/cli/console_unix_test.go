//go:build unix

package cli

import (
	"os"
	"path/filepath"
	"testing"
)

func TestOnlyACharacterDeviceCountsAsAConsole(t *testing.T) {
	devNull, err := os.Open(os.DevNull)
	if err != nil {
		t.Fatal(err)
	}
	defer devNull.Close()
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	defer w.Close()
	plain := filepath.Join(t.TempDir(), "token.txt")
	writePrivate(t, plain, "pht_fake\n")
	file, err := os.Open(plain)
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	// a terminal is a character device too: see the pseudo-terminal tests
	if !consoleInput(devNull) {
		t.Error("a character device was not counted")
	}
	if consoleInput(r) || consoleInput(file) || consoleInput(nil) {
		t.Error("a pipe, a file or nothing was counted as a console")
	}
}

// with a character device on standard input that is not a terminal that can hide typing (on a system
// with no hidden prompt that is every terminal), RealIO marks it, so auth login refuses instead of
// reading a token typed with echo on
func TestRealIOMarksACharacterDeviceOnStandardInput(t *testing.T) {
	devNull, err := os.Open(os.DevNull)
	if err != nil {
		t.Fatal(err)
	}
	defer devNull.Close()
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	defer w.Close()
	old := os.Stdin
	t.Cleanup(func() { os.Stdin = old })
	os.Stdin = devNull
	if got := RealIO(); got.InTTY || !got.InConsole {
		t.Fatalf("/dev/null on standard input: InTTY %v InConsole %v", got.InTTY, got.InConsole)
	}
	os.Stdin = r
	if got := RealIO(); got.InTTY || got.InConsole {
		t.Fatalf("a pipe on standard input: InTTY %v InConsole %v", got.InTTY, got.InConsole)
	}
}
