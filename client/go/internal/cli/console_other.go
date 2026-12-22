//go:build !windows

package cli

import "os"

// pipeExample shows how to hand the token over on standard input on this system.
const pipeExample = "phaemosctl auth login < token.txt"

// consoleInput reports whether f is a terminal or other device where a typed token would show, which is
// any character device. readToken asks isTerminal first, so a terminal that can hide typing still gets
// the hidden prompt. What is left is a terminal on a system with no hidden prompt (OpenBSD, illumos,
// Solaris and AIX among them) or one whose settings could not be read. Both are refused rather than read
// with echo on. /dev/null is a character device too and holds no token anyway.
func consoleInput(f *os.File) bool {
	if f == nil {
		return false
	}
	info, err := f.Stat()
	return err == nil && info.Mode()&os.ModeCharDevice != 0
}
