//go:build linux

package cli

import "syscall"

// the Linux termios requests. syscall defines them for every Linux architecture Go supports
const (
	ioctlGetTermios = syscall.TCGETS
	ioctlSetTermios = syscall.TCSETS
)
