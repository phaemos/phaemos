//go:build unix

package cli

import (
	"os"
	"syscall"
)

// ownedByMe reports whether the file belongs to the user running the tool. It is true where the owner
// cannot be told.
func ownedByMe(info os.FileInfo) bool {
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !ok {
		return true
	}
	return int(stat.Uid) == os.Getuid()
}

const permissionBitsApply = true

// openNoFollow makes an open fail on a link and not wait on a pipe: O_NOFOLLOW refuses a link in the
// last part of the name and O_NONBLOCK lets a pipe open at once, so the handle check can refuse it
const openNoFollow = syscall.O_NOFOLLOW | syscall.O_NONBLOCK
