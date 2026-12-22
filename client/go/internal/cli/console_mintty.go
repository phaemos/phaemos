package cli

import "strings"

// isMinttyPipeName reports whether a named pipe's name is one MSYS2 or Cygwin gives the terminal of a
// mintty window, such as \msys-1888ae32e00d56aa-pty0-from-master (newer versions add -nat for a program
// that is not their own). Only Windows calls it. It sits in a file every system builds, so its test runs
// everywhere.
func isMinttyPipeName(name string) bool {
	parts := strings.Split(strings.TrimPrefix(name, `\Device\NamedPipe`), "-")
	return len(parts) >= 5 &&
		(parts[0] == `\msys` || parts[0] == `\cygwin`) &&
		parts[1] != "" &&
		strings.HasPrefix(parts[2], "pty") &&
		(parts[3] == "from" || parts[3] == "to") &&
		parts[4] == "master"
}
