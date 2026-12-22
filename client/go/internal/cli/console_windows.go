//go:build windows

package cli

import (
	"os"
	"syscall"
	"unicode/utf16"
	"unsafe"
)

// pipeExample shows how to hand the token over on standard input on this system. bash has its own type
// builtin, so a Git Bash window needs the redirect instead.
const pipeExample = "type token.txt | phaemosctl auth login (in Git Bash: phaemosctl auth login < token.txt)"

// kernel32.dll is on the standard library's list of system DLLs, so it is loaded from the system folder
// only and never found through the search path
var procGetFileInformationByHandleEx = syscall.NewLazyDLL("kernel32.dll").NewProc("GetFileInformationByHandleEx")

// consoleInput reports whether f is somewhere a typed token would show. That is an interactive console
// or the pipe a mintty window (Git Bash, MSYS2 and Cygwin without ConPTY) hands a program in place of a
// console, since mintty echoes whatever is typed. Both checks only read.
func consoleInput(f *os.File) bool {
	if f == nil {
		return false
	}
	h := syscall.Handle(f.Fd())
	var mode uint32
	if syscall.GetConsoleMode(h, &mode) == nil {
		return true
	}
	return isMinttyPipeName(pipeName(h))
}

// fileNameInfo is FileNameInfo in FILE_INFO_BY_HANDLE_CLASS.
const fileNameInfo = 2

// pipeName returns the name of the named pipe behind h. It is "" for anything else and when the name
// cannot be read.
func pipeName(h syscall.Handle) string {
	if kind, err := syscall.GetFileType(h); err != nil || kind != syscall.FILE_TYPE_PIPE {
		return ""
	}
	if procGetFileInformationByHandleEx.Find() != nil {
		return ""
	}
	// FILE_NAME_INFO: the name's length in bytes, then the name in UTF-16. A longer name makes the call
	// fail, which reads as no name
	var info struct {
		length uint32
		name   [syscall.MAX_PATH]uint16
	}
	ok, _, _ := procGetFileInformationByHandleEx.Call(uintptr(h), fileNameInfo, uintptr(unsafe.Pointer(&info)), unsafe.Sizeof(info))
	if ok == 0 {
		return ""
	}
	n := int(info.length / 2)
	if n > len(info.name) {
		return ""
	}
	return string(utf16.Decode(info.name[:n]))
}
