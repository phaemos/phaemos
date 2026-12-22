//go:build unix && !aix && !solaris

// syscall has no Mkfifo for AIX, Solaris or illumos (which builds with the solaris tag too), so this
// test is left out there and the rest of the Unix tests still build

package cli

import (
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
)

func TestAConfigSwappedForAPipeIsRefusedWithoutWaiting(t *testing.T) {
	if !permissionBitsApply {
		t.Skip("named pipes are a Unix concern")
	}
	path := filepath.Join(t.TempDir(), "config")
	writePrivate(t, path, goodConfig)
	swapAfterCheck(t, func(p string) {
		_ = os.Remove(p)
		if err := syscall.Mkfifo(p, 0o600); err != nil {
			t.Fatal(err)
		}
	})
	// an open without O_NONBLOCK would wait here for a writer that never comes
	if _, err := loadConfig(path); err == nil || !strings.Contains(err.Error(), "not a regular file") {
		t.Fatalf("a pipe was not refused: %v", err)
	}
}
