//go:build linux || darwin || freebsd || netbsd || dragonfly

package cli

import (
	"bufio"
	"errors"
	"fmt"
	"io"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"unsafe"
)

// the terminal is read and set through the termios ioctls of the syscall package, so no external
// program runs while a token is typed and nothing is looked up through PATH. The request numbers come
// from termios_linux.go and termios_bsd.go.

func getTermios(fd uintptr) (syscall.Termios, error) {
	var t syscall.Termios
	if _, _, errno := syscall.Syscall(syscall.SYS_IOCTL, fd, ioctlGetTermios, uintptr(unsafe.Pointer(&t))); errno != 0 {
		return t, errno
	}
	return t, nil
}

func setTermios(fd uintptr, t *syscall.Termios) error {
	if _, _, errno := syscall.Syscall(syscall.SYS_IOCTL, fd, ioctlSetTermios, uintptr(unsafe.Pointer(t))); errno != 0 {
		return errno
	}
	return nil
}

// isTerminal asks the file for its terminal settings, which only a terminal has. /dev/null, a pipe
// and a regular file all refuse, so none of them is called a terminal.
func isTerminal(f *os.File) bool {
	if f == nil {
		return false
	}
	_, err := getTermios(f.Fd())
	return err == nil
}

// exitOnSignal ends the process after a signal arrived during the prompt and the terminal was put
// back. It is a variable so the tests can watch it instead of ending the test binary.
var exitOnSignal = os.Exit

// readSecretFromTerminal prompts on the terminal and reads a line without echoing it.
func readSecretFromTerminal(prompt string) (string, error) {
	tty, err := os.OpenFile("/dev/tty", os.O_RDWR, 0)
	if err != nil {
		return "", errors.New("there is no terminal to type the token at")
	}
	defer tty.Close()
	return readSecretFrom(tty, prompt)
}

// readSecretFrom turns echo off on tty, reads one line from it and puts the settings back.
func readSecretFrom(tty *os.File, prompt string) (string, error) {
	return readHidden(tty, tty, prompt)
}

// readHidden turns echo off on term, shows the prompt there and reads one line from in, which is the
// terminal itself outside the tests. The settings are put back on every way out: a normal return, a
// read error and an interrupt, quit, hang-up or termination signal. Without the signal handling, Ctrl+C
// at the prompt would leave the shell with echo off. Ctrl+\ (quit) would also leave echo off, after Go's
// default goroutine dump.
func readHidden(term *os.File, in io.Reader, prompt string) (string, error) {
	fd := term.Fd()
	saved, err := getTermios(fd)
	if err != nil {
		return "", errors.New("this is not a terminal that can hide typing, so the token will not be typed here: pipe it on standard input instead")
	}
	hidden := saved
	hidden.Lflag &^= syscall.ECHO
	fmt.Fprint(term, prompt)
	signals := make(chan os.Signal, 1)
	signal.Notify(signals, os.Interrupt, syscall.SIGQUIT, syscall.SIGTERM, syscall.SIGHUP)
	defer signal.Stop(signals)
	if err := setTermios(fd, &hidden); err != nil {
		return "", errors.New("cannot turn off echo on this terminal, so the token will not be typed here: pipe it on standard input instead")
	}
	restore := func() {
		_ = setTermios(fd, &saved)
		fmt.Fprintln(term)
	}
	done := make(chan struct{})
	defer close(done)
	go func() {
		select {
		case sig := <-signals:
			restore()
			code := 128 + 2
			if s, ok := sig.(syscall.Signal); ok {
				code = 128 + int(s)
			}
			exitOnSignal(code)
		case <-done:
		}
	}()
	line, err := bufio.NewReader(in).ReadString('\n')
	restore()
	if err != nil && !errors.Is(err, io.EOF) {
		return "", err
	}
	return strings.TrimSpace(line), nil
}
