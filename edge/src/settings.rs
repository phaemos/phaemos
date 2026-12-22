//! command line, key and address handling. Nothing here prints or stores the key anywhere but in
//! the `Config` it returns. `Config` hides it when printed.

use std::fmt;
use std::fs::{self, File};
use std::io::Read;
use std::path::{Path, PathBuf};

use crate::fsutil;
use crate::spool::Limits;

pub struct Config {
    pub api_url: String,
    pub api_key: String,
    pub spool: String,
    pub allow_insecure_http: bool,
    pub limits: Limits,
    pub max_line_bytes: usize,
    /// one-line notices for stderr, such as the use of an old variable name.
    pub notices: Vec<String>,
}

impl fmt::Debug for Config {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Config")
            .field("api_url", &self.api_url)
            .field("api_key", &"<hidden>")
            .field("spool", &self.spool)
            .field("allow_insecure_http", &self.allow_insecure_http)
            .finish_non_exhaustive()
    }
}

/// the longest input line the gateway will take. The proxy in front of the API takes a single post of
/// at most 64 KiB and stamping adds `observed_at`, `boot` and `seq` (under 100 bytes), so 256 bytes are
/// left for them. A real reading is a few kilobytes. The cap counts the bytes read and two later steps
/// can make a reading longer. A byte that is not UTF-8 becomes the three bytes of U+FFFD when the line
/// is decoded. Stamping writes the reading out again, so a number in an unusual form grows (`1e15`
/// becomes `1000000000000000.0`). A reading that grows past the limit this way still goes in a batch.
/// Sent on its own it is refused (413) and set aside in the rejected file, never lost quietly.
pub const MAX_LINE_BYTES: usize = 64 * 1024 - 256;
/// the largest key file read. A device key is well under a hundred bytes: a bigger file is the wrong
/// file and is not read into memory.
const KEY_FILE_MAX_BYTES: u64 = 4096;

/// the key is sent in a header, so it must be one line of visible characters.
fn clean_key(text: &str) -> Result<String, String> {
    let key = text.trim();
    if key.is_empty() {
        return Err("the API key is empty".to_string());
    }
    if !key.bytes().all(|b| b.is_ascii_graphic()) {
        return Err(
            "the API key has a space or a character that is not printable ASCII".to_string(),
        );
    }
    Ok(key.to_string())
}

/// reads the key from a file that only its owner can read. The file is opened once and the checks
/// are made on the open handle, so the file cannot be swapped between the check and the read.
///
/// # Errors
///
/// returns a message (never holding the key) when the file cannot be read, is readable by
/// anyone else, belongs to another user or holds no usable key.
pub fn read_key_file(path: &Path) -> Result<String, String> {
    // the kind is checked before the open as well: opening a FIFO waits for a writer, so one left
    // at the key's path would hang the start with no message. The checks on the open handle below
    // still hold if the file is swapped after this one
    let kind =
        fs::metadata(path).map_err(|e| format!("cannot read key file {}: {e}", path.display()))?;
    if !kind.is_file() {
        return Err(format!("key file {} is not a regular file", path.display()));
    }
    let file =
        File::open(path).map_err(|e| format!("cannot read key file {}: {e}", path.display()))?;
    let meta = file
        .metadata()
        .map_err(|e| format!("cannot read key file {}: {e}", path.display()))?;
    if !meta.is_file() {
        return Err(format!("key file {} is not a regular file", path.display()));
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::{MetadataExt, PermissionsExt};
        let mode = meta.permissions().mode() & 0o777;
        if mode & 0o077 != 0 {
            return Err(format!(
                "key file {} has mode {mode:03o}: other users can read it. Run chmod 600 on it",
                path.display()
            ));
        }
        if let Some(uid) = fsutil::current_uid() {
            if meta.uid() != uid {
                return Err(format!(
                    "key file {} belongs to another user",
                    path.display()
                ));
            }
        }
    }
    read_capped(file, path)
}

/// reads at most one byte more than `KEY_FILE_MAX_BYTES` from `source`, so a file far bigger than any
/// key (or one that never ends) is refused without being read in full.
fn read_capped(source: impl Read, path: &Path) -> Result<String, String> {
    let mut text = String::new();
    source
        .take(KEY_FILE_MAX_BYTES + 1)
        .read_to_string(&mut text)
        .map_err(|e| format!("cannot read key file {}: {e}", path.display()))?;
    if text.len() as u64 > KEY_FILE_MAX_BYTES {
        return Err(format!(
            "key file {} is over {KEY_FILE_MAX_BYTES} bytes: it is not a device key",
            path.display()
        ));
    }
    clean_key(&text)
}

/// the private state folder the spool lives in when `--spool` is not given: `STATE_DIRECTORY` (set
/// by systemd), else `$XDG_STATE_HOME/phaemos`, else `$HOME/.local/state/phaemos`. Never the working
/// directory.
///
/// # Errors
///
/// returns a message when none of those is set.
pub fn default_spool(env: &impl Fn(&str) -> Option<String>) -> Result<String, String> {
    let base = if let Some(dir) = env("STATE_DIRECTORY").filter(|d| !d.is_empty()) {
        PathBuf::from(dir.split(':').next().unwrap_or(""))
    } else if let Some(dir) = env("XDG_STATE_HOME").filter(|d| !d.is_empty()) {
        PathBuf::from(dir).join("phaemos")
    } else if let Some(home) = env("HOME").filter(|d| !d.is_empty()) {
        PathBuf::from(home).join(".local/state/phaemos")
    } else {
        return Err("no state folder: set STATE_DIRECTORY or HOME or pass --spool with a path in a private folder".to_string());
    };
    Ok(base.join("spool.jsonl").to_string_lossy().into_owned())
}

/// picks the key from the key file when one is named, else from `PHAEMOS_DEVICE_KEY`.
///
/// # Errors
///
/// returns a message when neither is given or the one given is not usable.
pub fn resolve_key(file: Option<&Path>, env_key: Option<&str>) -> Result<String, String> {
    match (file, env_key) {
        (Some(path), _) => read_key_file(path),
        (None, Some(key)) => clean_key(key),
        (None, None) => Err(
            "give the key in PHAEMOS_DEVICE_KEY or name a file with --key-file (mode 0600)"
                .to_string(),
        ),
    }
}

/// checks the API address. `https://` is always fine, `http://` only when plain HTTP was allowed.
///
/// # Errors
///
/// returns a message when the address is not usable.
pub fn check_api_url(url: &str, allow_insecure_http: bool) -> Result<String, String> {
    let url = url.trim().trim_end_matches('/');
    let rest = if let Some(rest) = url.strip_prefix("https://") {
        rest
    } else if let Some(rest) = url.strip_prefix("http://") {
        if !allow_insecure_http {
            return Err("the API address is http://, which sends the key and the readings unencrypted. Use https:// or pass --allow-insecure-http for bench testing only".to_string());
        }
        rest
    } else {
        return Err("the API address must start with https://".to_string());
    };
    if rest.is_empty() || rest.contains('@') || rest.contains(char::is_whitespace) {
        return Err("the API address has no host, holds credentials or has a space".to_string());
    }
    // the server answers 404 for a path with a trailing slash and never redirects it, so the address is the
    // base only and the gateway adds the route itself
    if let Some((_, path)) = rest.split_once('/') {
        return Err(format!(
            "the API address must be the base address only, for example https://api.example.org. Remove the path /{path} (the gateway adds /api/v1/telemetry itself)"
        ));
    }
    Ok(url.to_string())
}

fn number(flag: &str, value: &str) -> Result<u64, String> {
    value
        .parse()
        .map_err(|_| format!("{flag} needs a whole number"))
}

/// the options that take a value.
const WITH_VALUE: [&str; 8] = [
    "--url",
    "--api-url",
    "--key-file",
    "--api-key-file",
    "--spool",
    "--spool-max-mb",
    "--spool-max-age-hours",
    "--max-line-bytes",
];

/// what the command line asks for.
pub enum Parsed {
    Run(Box<Config>),
    Help,
    Version,
}

pub const HELP: &str = "phaemos-edge: reads readings as JSON lines on standard input, spools them to disk and forwards them to a PHAEMOS server

Usage:
  phaemos-edge --url <address> [options]

Examples:
  PHAEMOS_DEVICE_KEY=<device key> phaemos-edge --url https://api.example.org < readings.jsonl
  cat /dev/ttyUSB0 | phaemos-edge --url https://api.example.org --key-file /etc/phaemos/key

Options:
  --url <address>           the API address, https:// (default: PHAEMOS_URL)
  --key-file <path>         a file holding the device key, readable by its owner only (default: PHAEMOS_DEVICE_KEY_FILE)
  --spool <path>            the spool file (default: STATE_DIRECTORY, else XDG_STATE_HOME/phaemos, else ~/.local/state/phaemos)
  --spool-max-mb <n>        the most the spool keeps, in MiB (default 8)
  --spool-max-age-hours <n> the oldest reading the spool keeps (default 168)
  --max-line-bytes <n>      the longest input line, 1 to 65280 (default 65280)
  --allow-insecure-http     allow plain http:// (bench testing only: the key is not encrypted)
  --version                 print the version
  -h, --help                print this help
  An option may be written --name value or --name=value. --api-url and --api-key-file still work.

The device key comes from PHAEMOS_DEVICE_KEY or a key file, never from a flag, because a flag shows in the process list.
PHAEMOS_API_KEY and PHAEMOS_API_KEY_FILE are the old names and still work with a notice.

Each reading is stamped with the gateway's own boot, seq and observed_at before it is spooled. Readings are sent in batches
when the server has a batch route and one at a time when it has not.

Exit codes (the same meanings as phaemosctl where they apply):
  0  nothing is left in the spool, the input ended without a read error and no reading was lost to a failed write
  1  a failure on the gateway itself: the spool could not be opened or the boot counter could not be kept (the
     gateway stops at once), the input could not be read or a reading could not be spooled (both give 1 even with
     nothing left in the spool) or the last forwarding pass could not write a spool file and readings are left
  2  a usage error
  3  the server refused the key and readings are left in the spool
  6  the server refused the readings or the counter and readings are left in the spool
  7  the server rate limited the gateway and readings are left in the spool
  8  the server or the network failed and readings are left in the spool
";

fn split_equals(args: &[String]) -> Vec<String> {
    let mut out = Vec::with_capacity(args.len());
    for arg in args {
        match arg.split_once('=') {
            Some((name, value)) if name.starts_with("--") => {
                out.push(name.to_string());
                out.push(value.to_string());
            }
            _ => out.push(arg.clone()),
        }
    }
    out
}

/// parses the command line. `env` looks up an environment variable.
///
/// # Errors
///
/// returns a message for a flag that is unknown, missing its value or not allowed.
pub fn parse(args: &[String], env: impl Fn(&str) -> Option<String>) -> Result<Parsed, String> {
    let mut notices = Vec::new();
    let mut api_url = env("PHAEMOS_URL").filter(|u| !u.is_empty());
    let mut key_file = env("PHAEMOS_DEVICE_KEY_FILE").map(PathBuf::from);
    if key_file.is_none() {
        if let Some(old) = env("PHAEMOS_API_KEY_FILE") {
            notices.push(
                "PHAEMOS_API_KEY_FILE is the old name: use PHAEMOS_DEVICE_KEY_FILE".to_string(),
            );
            key_file = Some(PathBuf::from(old));
        }
    }
    let mut spool: Option<String> = None;
    let mut allow_insecure_http = false;
    let mut limits = Limits::default();
    let mut max_line_bytes = MAX_LINE_BYTES;
    let args = split_equals(args);
    let mut iter = args.iter();
    while let Some(flag) = iter.next() {
        match flag.as_str() {
            "-h" | "--help" => return Ok(Parsed::Help),
            "--version" => return Ok(Parsed::Version),
            "--allow-insecure-http" => {
                allow_insecure_http = true;
                continue;
            }
            "--api-key" | "--key" => {
                return Err("a key on the command line shows in the process list, so it is not accepted. Use PHAEMOS_DEVICE_KEY or --key-file".to_string());
            }
            _ => {}
        }
        if !WITH_VALUE.contains(&flag.as_str()) {
            return Err(format!("unknown option {flag}. Try --help"));
        }
        let value = iter.next().ok_or(format!("{flag} needs a value"))?;
        match flag.as_str() {
            "--url" | "--api-url" => api_url = Some(value.clone()),
            "--key-file" | "--api-key-file" => key_file = Some(PathBuf::from(value)),
            "--spool" => spool = Some(value.clone()),
            "--spool-max-mb" => limits.max_bytes = number(flag, value)?.saturating_mul(1024 * 1024),
            "--spool-max-age-hours" => {
                limits.max_age_secs = number(flag, value)?.saturating_mul(3600);
            }
            "--max-line-bytes" => {
                max_line_bytes =
                    usize::try_from(number(flag, value)?).map_err(|_| "too large".to_string())?;
            }
            other => return Err(format!("unknown option {other}. Try --help")),
        }
    }
    let api_url = check_api_url(
        &api_url.ok_or("--url is required (or PHAEMOS_URL)")?,
        allow_insecure_http,
    )?;
    let spool = match spool {
        Some(path) => path,
        None => default_spool(&env)?,
    };
    let mut env_key = env("PHAEMOS_DEVICE_KEY");
    if env_key.is_none() {
        if let Some(old) = env("PHAEMOS_API_KEY") {
            notices.push("PHAEMOS_API_KEY is the old name: use PHAEMOS_DEVICE_KEY".to_string());
            env_key = Some(old);
        }
    }
    let api_key = resolve_key(key_file.as_deref(), env_key.as_deref())?;
    if limits.max_bytes == 0 || max_line_bytes == 0 {
        return Err("the caps must be above zero".to_string());
    }
    if max_line_bytes > MAX_LINE_BYTES {
        return Err(format!(
            "--max-line-bytes is at most {MAX_LINE_BYTES}: the API cannot take a longer reading"
        ));
    }
    Ok(Parsed::Run(Box::new(Config {
        api_url,
        api_key,
        spool,
        allow_insecure_http,
        limits,
        max_line_bytes,
        notices,
    })))
}

#[cfg(test)]
mod tests {
    use super::{check_api_url, parse, read_key_file, resolve_key, Config, Parsed};
    use crate::scratch::Scratch;

    fn cfg(list: &[String], env: impl Fn(&str) -> Option<String>) -> Result<Config, String> {
        match parse(list, env)? {
            Parsed::Run(config) => Ok(*config),
            _ => Err("not a run".to_string()),
        }
    }

    fn args(list: &[&str]) -> Vec<String> {
        list.iter().map(|s| (*s).to_string()).collect()
    }

    fn no_env(_: &str) -> Option<String> {
        None
    }

    /// a key file in a folder of the test's own, which goes when the value is dropped.
    fn temp_file(name: &str, content: &str, mode: u32) -> Scratch {
        let path = Scratch::new("key", name, "key");
        std::fs::create_dir_all(path.dir()).unwrap();
        std::fs::write(&path, content).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(mode)).unwrap();
        }
        let _ = mode;
        path
    }

    #[test]
    fn key_on_the_command_line_is_refused_and_not_echoed() {
        let err = cfg(
            &args(&["--api-url", "https://a.b", "--api-key", "s3cret"]),
            no_env,
        )
        .unwrap_err();
        assert!(err.contains("process list"));
        assert!(!err.contains("s3cret"));
        let err = cfg(&args(&["--api-key=s3cret"]), no_env).unwrap_err();
        assert!(!err.contains("s3cret"));
    }

    #[test]
    fn key_comes_from_the_environment() {
        let env = |name: &str| match name {
            "PHAEMOS_DEVICE_KEY" => Some("abc123\n".to_string()),
            "HOME" => Some("/home/gw".to_string()),
            _ => None,
        };
        let config = cfg(&args(&["--api-url", "https://a.b/"]), env).unwrap();
        assert_eq!(config.api_key, "abc123");
        assert_eq!(config.api_url, "https://a.b");
        assert!(!format!("{config:?}").contains("abc123"));
    }

    #[test]
    fn missing_key_is_an_error() {
        assert!(cfg(&args(&["--api-url", "https://a.b"]), no_env).is_err());
    }

    #[test]
    #[cfg(unix)]
    fn key_file_must_be_private() {
        let good = temp_file("good", "filekey\n", 0o600);
        assert_eq!(read_key_file(&good).unwrap(), "filekey");
        for mode in [0o644, 0o640, 0o604] {
            let bad = temp_file("bad", "filekey", mode);
            let err = read_key_file(&bad).unwrap_err();
            assert!(err.contains("chmod 600"), "{mode:o}: {err}");
            assert!(!err.contains("filekey"));
        }
    }

    #[test]
    #[cfg(unix)]
    fn key_file_wins_over_the_environment() {
        let path = temp_file("wins", "fromfile", 0o600);
        assert_eq!(
            resolve_key(Some(&path), Some("fromenv")).unwrap(),
            "fromfile"
        );
    }

    #[test]
    fn key_with_a_newline_or_space_inside_is_refused() {
        assert!(resolve_key(None, Some("a b")).is_err());
        assert!(resolve_key(None, Some("a\nX-Evil: 1")).is_err());
        assert!(resolve_key(None, Some("  ")).is_err());
    }

    #[test]
    fn http_needs_the_flag() {
        assert!(check_api_url("http://10.0.0.2:8000", false).is_err());
        assert_eq!(
            check_api_url("http://10.0.0.2:8000/", true).unwrap(),
            "http://10.0.0.2:8000"
        );
        assert_eq!(
            check_api_url("https://api.example.org", false).unwrap(),
            "https://api.example.org"
        );
        assert!(check_api_url("ftp://x", true).is_err());
        // trailing slashes are stripped and a path is refused with a plain message
        assert_eq!(
            check_api_url("https://api.example.org//", false).unwrap(),
            "https://api.example.org"
        );
        for bad in [
            "https://h/api/v1/telemetry",
            "https://h/api/v1/telemetry/",
            "https://h/api/",
            "http://h:8000/x/",
        ] {
            let err = check_api_url(bad, true).unwrap_err();
            assert!(
                err.contains("base address only") && err.contains("Remove the path"),
                "{bad}: {err}"
            );
        }
        assert!(check_api_url("https://user:pw@host", false).is_err());
        assert!(check_api_url("https://", false).is_err());
    }

    #[test]
    fn flags_and_caps_parse() {
        let env = |name: &str| match name {
            "PHAEMOS_DEVICE_KEY" => Some("k".to_string()),
            "HOME" => Some("/home/gw".to_string()),
            _ => None,
        };
        let config = cfg(
            &args(&[
                "--api-url",
                "http://h",
                "--allow-insecure-http",
                "--spool-max-mb",
                "2",
                "--spool-max-age-hours",
                "1",
                "--max-line-bytes",
                "100",
            ]),
            env,
        )
        .unwrap();
        assert!(config.allow_insecure_http);
        assert_eq!(config.limits.max_bytes, 2 * 1024 * 1024);
        assert_eq!(config.limits.max_age_secs, 3600);
        assert_eq!(config.max_line_bytes, 100);
    }

    #[test]
    fn unknown_flag_and_missing_value() {
        let err = cfg(&args(&["--nope"]), no_env).unwrap_err();
        assert!(err.contains("unknown option --nope"), "{err}");
        assert!(cfg(&args(&["--nope", "1"]), no_env).is_err());
        assert!(cfg(&args(&["--api-url"]), no_env)
            .unwrap_err()
            .contains("needs a value"));
    }

    #[test]
    fn the_spool_defaults_to_a_private_state_folder_and_never_the_working_directory() {
        let home = |n: &str| (n == "HOME").then(|| "/home/gw".to_string());
        assert_eq!(
            super::default_spool(&home).unwrap(),
            "/home/gw/.local/state/phaemos/spool.jsonl"
        );
        let xdg = |n: &str| match n {
            "XDG_STATE_HOME" => Some("/x".to_string()),
            "HOME" => Some("/home/gw".to_string()),
            _ => None,
        };
        assert_eq!(
            super::default_spool(&xdg).unwrap(),
            "/x/phaemos/spool.jsonl"
        );
        let systemd =
            |n: &str| (n == "STATE_DIRECTORY").then(|| "/var/lib/phaemos:/other".to_string());
        assert_eq!(
            super::default_spool(&systemd).unwrap(),
            "/var/lib/phaemos/spool.jsonl"
        );
        assert!(super::default_spool(&no_env).is_err());
    }

    #[test]
    fn spool_flag_overrides_the_default() {
        let env = |n: &str| (n == "PHAEMOS_DEVICE_KEY").then(|| "k".to_string());
        let config = cfg(
            &args(&["--api-url", "https://a.b", "--spool", "/tmp/x/s.jsonl"]),
            env,
        )
        .unwrap();
        assert_eq!(config.spool, "/tmp/x/s.jsonl");
    }

    #[test]
    #[cfg(unix)]
    fn key_file_that_is_a_link_to_a_loose_file_is_judged_by_the_target() {
        let loose = temp_file("linktarget", "filekey", 0o644);
        let link = loose.with_file_name("link");
        std::os::unix::fs::symlink(&loose, &link).unwrap();
        // refused for the target's mode and not for being a link
        let err = read_key_file(&link).unwrap_err();
        assert!(
            err.contains("mode 644") && err.contains("chmod 600"),
            "{err}"
        );
    }

    #[test]
    #[cfg(unix)]
    fn a_key_file_that_is_a_link_to_a_private_file_is_read_through_the_link() {
        // a key kept behind a link (a mounted secret for example) is judged by its target, so a
        // target only its owner can read is taken
        let private = temp_file("linkprivate", "filekey\n", 0o600);
        let link = private.with_file_name("link");
        std::os::unix::fs::symlink(&private, &link).unwrap();
        assert_eq!(read_key_file(&link).unwrap(), "filekey");
        // a link that leads nowhere is reported as a file that cannot be read
        let dangling = private.with_file_name("dangling");
        std::os::unix::fs::symlink(private.with_file_name("missing"), &dangling).unwrap();
        let err = read_key_file(&dangling).unwrap_err();
        assert!(err.contains("cannot read key file"), "{err}");
    }

    #[test]
    fn help_and_version_are_answers_and_not_errors() {
        assert!(matches!(
            parse(&args(&["--help"]), no_env),
            Ok(Parsed::Help)
        ));
        assert!(matches!(parse(&args(&["-h"]), no_env), Ok(Parsed::Help)));
        assert!(matches!(
            parse(&args(&["--version"]), no_env),
            Ok(Parsed::Version)
        ));
        // they need no key and no address
        assert!(matches!(
            parse(&args(&["--url", "https://a.b", "--help"]), no_env),
            Ok(Parsed::Help)
        ));
        for needle in [
            "--url",
            "--key-file",
            "PHAEMOS_DEVICE_KEY",
            "Exit codes",
            "--version",
            "Examples:",
        ] {
            assert!(super::HELP.contains(needle), "{needle}");
        }
    }

    /// what `--help` says about one exit code, with its continuation lines joined.
    fn exit_code_help(code: u8) -> String {
        let mut text = String::new();
        let mut inside = false;
        for line in super::HELP.lines() {
            if let Some(rest) = line.strip_prefix(&format!("  {code}  ")) {
                inside = true;
                text.push_str(rest);
            } else if inside && line.starts_with("     ") {
                text.push(' ');
                text.push_str(line.trim());
            } else {
                inside = false;
            }
        }
        text
    }

    #[test]
    fn the_exit_code_help_promises_no_more_than_the_gateway_returns() {
        // `exit_for` in main gives 1 with nothing left in the spool only for an input that failed or a
        // reading that could not be spooled. A spool file that could not be written gives 1 only when
        // readings are left, so the help must not promise it for every run
        let zero = exit_code_help(0);
        assert!(zero.starts_with("nothing is left in the spool"), "{zero}");
        assert!(!zero.contains("nothing failed"), "{zero}");
        let one = exit_code_help(1);
        let always = one
            .find("even with nothing left in the spool")
            .unwrap_or_else(|| panic!("{one}"));
        let with_readings_left = one
            .find("could not write a spool file and readings are left")
            .unwrap_or_else(|| panic!("{one}"));
        assert!(
            one[..always].contains("the input could not be read")
                && one[..always].contains("a reading could not be spooled"),
            "{one}"
        );
        assert!(always < with_readings_left, "{one}");
    }

    #[test]
    fn options_may_use_an_equals_sign() {
        let env = |name: &str| match name {
            "PHAEMOS_DEVICE_KEY" => Some("k".to_string()),
            "HOME" => Some("/home/gw".to_string()),
            _ => None,
        };
        let config = cfg(
            &args(&[
                "--url=https://a.b",
                "--spool-max-mb=3",
                "--spool=/tmp/s.jsonl",
            ]),
            env,
        )
        .unwrap();
        assert_eq!(
            (
                config.api_url.as_str(),
                config.limits.max_bytes,
                config.spool.as_str()
            ),
            ("https://a.b", 3 * 1024 * 1024, "/tmp/s.jsonl")
        );
    }

    #[test]
    fn a_key_given_as_equals_is_still_refused_and_not_echoed() {
        let err = cfg(&args(&["--url", "https://a.b", "--key=s3cret"]), no_env).unwrap_err();
        assert!(err.contains("process list") && !err.contains("s3cret"));
    }

    #[test]
    fn the_address_comes_from_a_flag_then_the_environment() {
        let env = |name: &str| match name {
            "PHAEMOS_URL" => Some("https://from.env".to_string()),
            "PHAEMOS_DEVICE_KEY" => Some("k".to_string()),
            "HOME" => Some("/h".to_string()),
            _ => None,
        };
        assert_eq!(cfg(&args(&[]), env).unwrap().api_url, "https://from.env");
        assert_eq!(
            cfg(&args(&["--url", "https://flag"]), env).unwrap().api_url,
            "https://flag"
        );
        assert_eq!(
            cfg(&args(&["--api-url", "https://old.name"]), env)
                .unwrap()
                .api_url,
            "https://old.name"
        );
        assert!(cfg(&args(&[]), |n: &str| (n == "PHAEMOS_DEVICE_KEY")
            .then(|| "k".to_string()))
        .is_err());
    }

    #[test]
    fn the_old_variable_names_work_with_one_notice_each() {
        let env = |name: &str| match name {
            "PHAEMOS_API_KEY" => Some("oldkey".to_string()),
            "HOME" => Some("/h".to_string()),
            _ => None,
        };
        let config = cfg(&args(&["--url", "https://a.b"]), env).unwrap();
        assert_eq!(config.api_key, "oldkey");
        assert_eq!(
            config.notices,
            vec!["PHAEMOS_API_KEY is the old name: use PHAEMOS_DEVICE_KEY".to_string()]
        );
        let both = |name: &str| match name {
            "PHAEMOS_API_KEY" => Some("oldkey".to_string()),
            "PHAEMOS_DEVICE_KEY" => Some("newkey".to_string()),
            "HOME" => Some("/h".to_string()),
            _ => None,
        };
        let config = cfg(&args(&["--url", "https://a.b"]), both).unwrap();
        assert_eq!(
            (config.api_key.as_str(), config.notices.len()),
            ("newkey", 0)
        );
    }

    #[test]
    #[cfg(unix)]
    fn the_key_file_flag_and_its_old_name_both_work() {
        let path = temp_file("keyfileflag", "filekey", 0o600);
        let env = |n: &str| (n == "HOME").then(|| "/h".to_string());
        for flag in ["--key-file", "--api-key-file"] {
            let config = cfg(
                &args(&["--url", "https://a.b", flag, path.to_str().unwrap()]),
                env,
            )
            .unwrap();
            assert_eq!(config.api_key, "filekey");
        }
    }

    #[test]
    fn the_line_cap_must_be_between_one_and_the_apis_limit() {
        let env = |name: &str| match name {
            "PHAEMOS_DEVICE_KEY" => Some("k".to_string()),
            "HOME" => Some("/h".to_string()),
            _ => None,
        };
        let line = |n: &str| cfg(&args(&["--url", "https://a.b", "--max-line-bytes", n]), env);
        assert!(line("0").unwrap_err().contains("above zero"));
        assert_eq!(line("65280").unwrap().max_line_bytes, 65280);
        assert!(line("65281").unwrap_err().contains("at most 65280"));
        assert!(line("18446744073709551615").is_err());
        assert_eq!(
            cfg(&args(&["--url", "https://a.b"]), env)
                .unwrap()
                .max_line_bytes,
            65280
        );
    }

    #[test]
    #[cfg(unix)]
    fn a_key_file_bigger_than_any_key_is_refused_without_reading_it_all() {
        let big = temp_file("bigkey", &"k".repeat(4097), 0o600);
        let err = read_key_file(&big).unwrap_err();
        assert!(err.contains("over 4096 bytes"), "{err}");
        assert!(!err.contains("kkkk"));
        let fits = temp_file("fitkey", &format!("{}\n", "k".repeat(4095)), 0o600);
        assert_eq!(read_key_file(&fits).unwrap().len(), 4095);
    }

    /// a key file that never ends: it hands out key characters and fails once more than one byte past
    /// the cap has been asked for, so a reader that goes on reading gets an error and not a refusal.
    struct Endless {
        given: u64,
    }

    impl std::io::Read for Endless {
        fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
            if self.given > super::KEY_FILE_MAX_BYTES {
                return Err(std::io::Error::other("read past the cap"));
            }
            buf.fill(b'k');
            self.given += buf.len() as u64;
            Ok(buf.len())
        }
    }

    #[test]
    fn a_key_file_is_read_no_further_than_one_byte_past_the_cap() {
        let mut source = Endless { given: 0 };
        let err = super::read_capped(&mut source, std::path::Path::new("/k")).unwrap_err();
        assert!(err.contains("over 4096 bytes"), "{err}");
        assert_eq!(source.given, 4097);
    }

    #[test]
    #[cfg(unix)]
    fn a_fifo_at_the_key_path_is_refused_without_waiting_for_a_writer() {
        let path = Scratch::new("key", "fifo", "key");
        std::fs::create_dir_all(path.dir()).unwrap();
        let made = std::process::Command::new("mkfifo")
            .arg(&*path)
            .status()
            .unwrap();
        assert!(made.success());
        let (tx, rx) = std::sync::mpsc::channel();
        let target = path.to_path_buf();
        std::thread::spawn(move || {
            let _ = tx.send(read_key_file(&target));
        });
        if let Ok(result) = rx.recv_timeout(std::time::Duration::from_secs(5)) {
            let err = result.unwrap_err();
            assert!(err.contains("not a regular file"), "{err}");
        } else {
            // a writer releases the reader stuck in the open, so the test fails and does not hang
            let _ = std::fs::OpenOptions::new().write(true).open(&*path);
            panic!("reading the key file waited for a writer on a FIFO");
        }
    }
}
