//go:build !unix

package cli

import "os"

func ownedByMe(os.FileInfo) bool { return true }

const permissionBitsApply = false

// openNoFollow adds nothing where links and pipes are not a concern of the open call
const openNoFollow = 0
