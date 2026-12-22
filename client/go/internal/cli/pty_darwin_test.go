//go:build darwin

package cli

import (
	"bytes"
	"os"
	"syscall"
	"testing"
	"unsafe"
)

// openPty makes a real pseudo-terminal pair with the standard library only
func openPty(t *testing.T) (master, slave *os.File) {
	t.Helper()
	m, err := os.OpenFile("/dev/ptmx", os.O_RDWR|syscall.O_NOCTTY, 0)
	if err != nil {
		t.Skipf("no pseudo-terminals here: %v", err)
	}
	ioctl := func(req, arg uintptr) {
		if _, _, errno := syscall.Syscall(syscall.SYS_IOCTL, m.Fd(), req, arg); errno != 0 {
			t.Fatalf("ioctl %#x: %v", req, errno)
		}
	}
	ioctl(syscall.TIOCPTYGRANT, 0)
	ioctl(syscall.TIOCPTYUNLK, 0)
	var name [128]byte
	ioctl(syscall.TIOCPTYGNAME, uintptr(unsafe.Pointer(&name[0])))
	s, err := os.OpenFile(string(name[:bytes.IndexByte(name[:], 0)]), os.O_RDWR|syscall.O_NOCTTY, 0)
	if err != nil {
		t.Fatal(err)
	}
	return m, s
}
