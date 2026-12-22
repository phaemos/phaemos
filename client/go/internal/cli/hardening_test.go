//go:build unix

package cli

import (
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"testing"
)

func TestAnExportFileIsOwnerOnly(t *testing.T) {
	if !permissionBitsApply {
		t.Skip("file modes do not apply here")
	}
	// a umask of zero shows the mode the tool asks for, not the one the umask leaves
	old := syscall.Umask(0)
	defer syscall.Umask(old)
	f := newFake(t)
	e := newEnv(t, f)
	target := filepath.Join(e.dir, "out.csv")
	if _, errs, code := e.run("readings", "export", "press-01", "--from", "7d", "--out", target); code != 0 {
		t.Fatalf("%d %s", code, errs)
	}
	assertMode(t, target, 0o600)
	if _, errs, code := e.run("readings", "export", "press-01", "--from", "7d", "--out", target, "--force"); code != 0 {
		t.Fatalf("%d %s", code, errs)
	}
	assertMode(t, target, 0o600)
}

func assertMode(t *testing.T, path string, want os.FileMode) {
	t.Helper()
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if got := info.Mode().Perm(); got != want {
		t.Fatalf("%s has mode %03o, want %03o", path, got, want)
	}
}

const goodConfig = "profile = default\n\n[default]\nurl = https://api.example.org\n"
const otherConfig = "profile = other\n\n[other]\nurl = https://swapped.example.org\n"

func writePrivate(t *testing.T, path, text string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
}

// swapAfterCheck replaces the config file in the gap between its check and its open
func swapAfterCheck(t *testing.T, swap func(path string)) {
	t.Helper()
	old := afterConfigCheck
	afterConfigCheck = swap
	t.Cleanup(func() { afterConfigCheck = old })
}

func TestAConfigSwappedForALinkAfterTheCheckIsRefused(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("links need privileges on Windows")
	}
	dir := t.TempDir()
	path, elsewhere := filepath.Join(dir, "config"), filepath.Join(dir, "elsewhere")
	writePrivate(t, path, goodConfig)
	writePrivate(t, elsewhere, otherConfig)
	swapAfterCheck(t, func(p string) {
		_ = os.Remove(p)
		if err := os.Symlink(elsewhere, p); err != nil {
			t.Fatal(err)
		}
	})
	// the link is refused at the open itself and is never followed, so the message names a link
	cfg, err := loadConfig(path)
	if err == nil || !strings.Contains(err.Error(), "link") {
		t.Fatalf("a link swapped in after the check was opened: %v %v", cfg, err)
	}
}

func TestAConfigSwappedForAnotherFileAfterTheCheckIsRefused(t *testing.T) {
	dir := t.TempDir()
	path, elsewhere := filepath.Join(dir, "config"), filepath.Join(dir, "elsewhere")
	writePrivate(t, path, goodConfig)
	writePrivate(t, elsewhere, otherConfig)
	swapAfterCheck(t, func(p string) {
		if err := os.Rename(elsewhere, p); err != nil {
			t.Fatal(err)
		}
	})
	if cfg, err := loadConfig(path); err == nil || !strings.Contains(err.Error(), "changed") {
		t.Fatalf("a file swapped in after the check was read: %v %v", cfg, err)
	}
}

func TestAConfigMadeReadableAfterTheCheckIsRefused(t *testing.T) {
	if !permissionBitsApply {
		t.Skip("file modes do not apply here")
	}
	path := filepath.Join(t.TempDir(), "config")
	writePrivate(t, path, goodConfig)
	swapAfterCheck(t, func(p string) {
		if err := os.Chmod(p, 0o644); err != nil {
			t.Fatal(err)
		}
	})
	if _, err := loadConfig(path); err == nil || !strings.Contains(err.Error(), "other users can read it") {
		t.Fatalf("the check on the open handle did not run: %v", err)
	}
}

func TestAnUntouchedConfigStillLoads(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config")
	writePrivate(t, path, goodConfig)
	cfg, err := loadConfig(path)
	if err != nil || cfg.Profiles["default"].URL != "https://api.example.org" {
		t.Fatalf("%v %v", cfg, err)
	}
}

func TestSaveThroughALinkedFolderWritesIntoItsTarget(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("links need privileges on Windows")
	}
	root := t.TempDir()
	real, link := filepath.Join(root, "real"), filepath.Join(root, "link")
	if err := os.Mkdir(real, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(real, link); err != nil {
		t.Fatal(err)
	}
	cfg := newConfig()
	cfg.profile("default").URL = "https://api.example.org"
	// a linked config folder (common where dotfiles are kept elsewhere) is followed: the checks apply to
	// the folder the link points at
	if err := cfg.save(filepath.Join(link, "config")); err != nil {
		t.Fatal(err)
	}
	info, err := os.Lstat(filepath.Join(real, "config"))
	if err != nil || !info.Mode().IsRegular() {
		t.Fatalf("the file did not land in the target folder: %v", err)
	}
	if permissionBitsApply {
		assertMode(t, filepath.Join(real, "config"), 0o600)
	}
	if _, err := loadConfig(filepath.Join(link, "config")); err != nil {
		t.Fatalf("the saved file does not load again: %v", err)
	}
}

func TestSaveThroughALinkToASharedFolderIsRefused(t *testing.T) {
	if !permissionBitsApply {
		t.Skip("file modes do not apply here")
	}
	root := t.TempDir()
	shared, link := filepath.Join(root, "shared"), filepath.Join(root, "link")
	if err := os.Mkdir(shared, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(shared, 0o777); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(shared, link); err != nil {
		t.Fatal(err)
	}
	err := newConfig().save(filepath.Join(link, "config"))
	if err == nil || !strings.Contains(err.Error(), "written by other users") {
		t.Fatalf("a link to a folder anyone can write was accepted: %v", err)
	}
	if _, err := os.Stat(filepath.Join(shared, "config")); !os.IsNotExist(err) {
		t.Fatal("a file was written into the shared folder")
	}
}

func TestSaveReplacesALinkAtTheFileNameInsteadOfWritingThroughIt(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("links need privileges on Windows")
	}
	dir := t.TempDir()
	path, victim := filepath.Join(dir, "config"), filepath.Join(dir, "victim")
	writePrivate(t, victim, "keep me\n")
	if err := os.Symlink(victim, path); err != nil {
		t.Fatal(err)
	}
	if err := newConfig().save(path); err != nil {
		t.Fatal(err)
	}
	if data, _ := os.ReadFile(victim); string(data) != "keep me\n" {
		t.Fatalf("save wrote through the link: %q", data)
	}
	if info, _ := os.Lstat(path); info.Mode()&os.ModeSymlink != 0 {
		t.Fatal("the link is still there")
	}
}

func TestSttyIsNeverTakenFromPath(t *testing.T) {
	if !permissionBitsApply {
		t.Skip("stty is a Unix program")
	}
	dir := t.TempDir()
	marker := filepath.Join(dir, "ran")
	fake := "#!/bin/sh\ntouch " + marker + "\nexit 0\n"
	if err := os.WriteFile(filepath.Join(dir, "stty"), []byte(fake), 0o700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir)
	reader, writer, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Close()
	defer writer.Close()
	if isTerminal(reader) {
		t.Fatal("a pipe was called a terminal")
	}
	if devNull, err := os.Open(os.DevNull); err == nil {
		if isTerminal(devNull) {
			t.Fatal("/dev/null was called a terminal")
		}
		_ = devNull.Close()
	}
	if _, err := os.Stat(marker); err == nil {
		t.Fatal("the stty found through PATH was run")
	}
}
