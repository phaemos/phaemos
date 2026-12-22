//go:build darwin || linux

package cli

import (
	"bytes"
	"errors"
	"io"
	"os"
	"strings"
	"syscall"
	"testing"
	"time"
)

func echoOn(t *testing.T, f *os.File) bool {
	t.Helper()
	state, err := getTermios(f.Fd())
	if err != nil {
		t.Fatal(err)
	}
	return state.Lflag&syscall.ECHO != 0
}

// waitFor polls until cond holds, since the read runs in another goroutine
func waitFor(t *testing.T, what string, cond func() bool) {
	t.Helper()
	for end := time.Now().Add(5 * time.Second); time.Now().Before(end); time.Sleep(5 * time.Millisecond) {
		if cond() {
			return
		}
	}
	t.Fatalf("timed out waiting for %s", what)
}

type secretResult struct {
	text string
	err  error
}

// startRead reads a hidden line on term, taking the line from in
func startRead(term *os.File, in io.Reader) chan secretResult {
	out := make(chan secretResult, 1)
	go func() {
		text, err := readHidden(term, in, "token: ")
		out <- secretResult{text, err}
	}()
	return out
}

func finished(t *testing.T, got chan secretResult) secretResult {
	t.Helper()
	select {
	case res := <-got:
		return res
	case <-time.After(5 * time.Second):
		t.Fatal("the read did not end")
		return secretResult{}
	}
}

// shownOn collects what the terminal showed, read from the far side, until it holds until. The read
// runs in a goroutine so a test that never sees it fails instead of hanging.
func shownOn(t *testing.T, master *os.File, until string) string {
	t.Helper()
	got := make(chan string, 1)
	go func() {
		var seen []byte
		buf := make([]byte, 256)
		for !bytes.Contains(seen, []byte(until)) {
			n, err := master.Read(buf)
			seen = append(seen, buf[:n]...)
			if err != nil {
				break
			}
		}
		got <- string(seen)
	}()
	select {
	case shown := <-got:
		return shown
	case <-time.After(5 * time.Second):
		t.Fatalf("the terminal never showed %q", until)
		return ""
	}
}

func TestAPseudoTerminalIsATerminalAndAPipeIsNot(t *testing.T) {
	master, slave := openPty(t)
	defer master.Close()
	defer slave.Close()
	if !isTerminal(slave) {
		t.Fatal("a real pseudo-terminal was not called a terminal")
	}
	r, w, _ := os.Pipe()
	defer r.Close()
	defer w.Close()
	if isTerminal(r) {
		t.Fatal("a pipe was called a terminal")
	}
}

func TestTheTokenIsReadWithEchoOffAndEchoComesBack(t *testing.T) {
	master, slave := openPty(t)
	defer master.Close()
	defer slave.Close()
	if !echoOn(t, slave) {
		t.Fatal("a new terminal should start with echo on")
	}
	got := startRead(slave, slave)
	waitFor(t, "echo to turn off", func() bool { return !echoOn(t, slave) })
	// the far side sees what a person at the terminal sees. The prompt must be there before anything is
	// typed: a person who sees no prompt does not know the tool is waiting for the token
	if before := shownOn(t, master, "token: "); before != "token: " {
		t.Fatalf("before the token was typed the terminal showed %q", before)
	}
	if _, err := master.Write([]byte("pht_fake_token_value\n")); err != nil {
		t.Fatal(err)
	}
	res := finished(t, got)
	if res.err != nil || res.text != "pht_fake_token_value" {
		t.Fatalf("got %q %v", res.text, res.err)
	}
	if !echoOn(t, slave) {
		t.Fatal("echo was left off after the token was read")
	}
	// after the prompt only the new line written once the settings are back. The token never shows
	if after := shownOn(t, master, "\n"); strings.Contains(after, "pht_fake_token_value") {
		t.Fatalf("after the prompt the terminal showed %q", after)
	}
}

func TestEchoComesBackWhenTheReadFails(t *testing.T) {
	// the line comes from a pipe the test can break while echo is set on a live terminal. Closing the
	// terminal's far side would not do. On Linux that hangs up the terminal, which then refuses every
	// request for its settings. On macOS the read only ends with an end of file
	broken := errors.New("the line could not be read")
	for _, tc := range []struct {
		name string
		end  func(w *io.PipeWriter)
		want error
	}{
		{"a read error", func(w *io.PipeWriter) { _ = w.CloseWithError(broken) }, broken},
		{"an end of input with no line", func(w *io.PipeWriter) { _ = w.Close() }, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			master, slave := openPty(t)
			defer master.Close()
			defer slave.Close()
			r, w := io.Pipe()
			got := startRead(slave, r)
			waitFor(t, "echo to turn off", func() bool { return !echoOn(t, slave) })
			tc.end(w)
			res := finished(t, got)
			if !errors.Is(res.err, tc.want) || res.text != "" {
				t.Fatalf("got %q %v, want an empty line and %v", res.text, res.err, tc.want)
			}
			if !echoOn(t, slave) {
				t.Fatal("echo was left off")
			}
		})
	}
}

func TestEchoComesBackOnAnInterruptAQuitAHangUpOrATermination(t *testing.T) {
	for _, tc := range []struct {
		sig  syscall.Signal
		code int
	}{
		{syscall.SIGINT, 130},
		// Ctrl+\ sends a quit. Unwatched, Go dumps its goroutines and exits 2 with echo still off
		{syscall.SIGQUIT, 131},
		{syscall.SIGHUP, 129},
		{syscall.SIGTERM, 143},
	} {
		t.Run(tc.sig.String(), func(t *testing.T) {
			master, slave := openPty(t)
			defer master.Close()
			defer slave.Close()
			exited := make(chan int, 1)
			old := exitOnSignal
			exitOnSignal = func(code int) { exited <- code }
			t.Cleanup(func() { exitOnSignal = old })
			got := startRead(slave, slave)
			waitFor(t, "echo to turn off", func() bool { return !echoOn(t, slave) })
			if err := syscall.Kill(os.Getpid(), tc.sig); err != nil {
				t.Fatal(err)
			}
			select {
			case code := <-exited:
				if code != tc.code {
					t.Fatalf("exit code %d, want %d", code, tc.code)
				}
			case <-time.After(5 * time.Second):
				t.Fatalf("%v was not handled", tc.sig)
			}
			if !echoOn(t, slave) {
				t.Fatalf("echo was left off after %v", tc.sig)
			}
			// the stand-in exit returns, so end the read that is still waiting
			_, _ = master.Write([]byte("\n"))
			finished(t, got)
		})
	}
}

func TestATerminalOnStandardInputGetsTheHiddenPromptAndCountsAsAConsole(t *testing.T) {
	master, slave := openPty(t)
	defer master.Close()
	defer slave.Close()
	// a terminal is a character device, so if its settings could not be read the refusal still applies and
	// the token is never read with echo on
	if !consoleInput(slave) {
		t.Fatal("a terminal was not counted as a place where typing shows")
	}
	old := os.Stdin
	os.Stdin = slave
	t.Cleanup(func() { os.Stdin = old })
	got := RealIO()
	// both flags at once is the state the auth login test gives its fake terminal
	if !got.InTTY || !got.InConsole || got.ReadSecret == nil {
		t.Fatalf("a terminal on standard input: InTTY %v InConsole %v hidden prompt %v", got.InTTY, got.InConsole, got.ReadSecret != nil)
	}
}
