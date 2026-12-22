//go:build darwin || freebsd || netbsd || dragonfly

package cli

import "syscall"

// the BSD termios requests, which macOS shares
const (
	ioctlGetTermios = syscall.TIOCGETA
	ioctlSetTermios = syscall.TIOCSETA
)
