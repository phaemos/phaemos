//! a folder of a test's own under the system's temporary folder. It is removed when the value is
//! dropped, so a test leaves nothing behind when it ends, on a panic too (the value is dropped as the
//! stack unwinds). Only a process that is killed leaves its folders.

use std::fs;
use std::ops::Deref;
use std::path::{Path, PathBuf};

pub(crate) struct Scratch {
    dir: PathBuf,
    path: PathBuf,
}

impl Scratch {
    /// a fresh folder for test `name` of module `module` and the path of `file` inside it. Neither is
    /// created here.
    pub(crate) fn new(module: &str, name: &str, file: &str) -> Self {
        let dir = std::env::temp_dir().join(format!(
            "phaemos-edge-{module}-{name}-{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        Self {
            path: dir.join(file),
            dir,
        }
    }

    /// the folder itself.
    pub(crate) fn dir(&self) -> &Path {
        &self.dir
    }
}

impl Deref for Scratch {
    type Target = PathBuf;

    fn deref(&self) -> &PathBuf {
        &self.path
    }
}

impl AsRef<Path> for Scratch {
    fn as_ref(&self) -> &Path {
        &self.path
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.dir);
    }
}

mod tests {
    use super::Scratch;
    use std::fs;

    #[test]
    fn the_folder_goes_when_the_test_ends_and_when_it_panics() {
        let scratch = Scratch::new("scratch", "ends", "file");
        fs::create_dir_all(scratch.dir()).unwrap();
        fs::write(&*scratch, "x").unwrap();
        let dir = scratch.dir().to_path_buf();
        drop(scratch);
        assert!(!dir.exists(), "{} was left behind", dir.display());

        let seen = std::sync::Mutex::new(None);
        let outcome = std::panic::catch_unwind(|| {
            let scratch = Scratch::new("scratch", "panics", "file");
            fs::create_dir_all(scratch.dir()).unwrap();
            fs::write(&*scratch, "x").unwrap();
            *seen.lock().unwrap() = Some(scratch.dir().to_path_buf());
            panic!("a failing test");
        });
        assert!(outcome.is_err());
        let dir = seen.into_inner().unwrap().unwrap();
        assert!(
            !dir.exists(),
            "{} was left behind by a test that panicked",
            dir.display()
        );
    }
}
