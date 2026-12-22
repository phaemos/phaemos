//go:build !(linux || darwin || freebsd || netbsd || dragonfly)

package cli

import (
	"errors"
	"os"
)

// isTerminal is false here: no external program is run to ask (on Windows a fixed path such as
// /bin/stty resolves against the drive root, where any user may create it). Output stays plain and
// the token is never prompted for.
func isTerminal(*os.File) bool { return false }

// readSecretFromTerminal offers no hidden prompt on these systems, Windows included.
func readSecretFromTerminal(string) (string, error) {
	return "", errors.New("a hidden prompt is not offered on this system: pipe the token on standard input")
}
