//! The asset protocol's run-time grant (AUD-4, NFR-5).
//!
//! The front end plays kept audio and speaker clips through Tauri's asset protocol, so no
//! process opens a listening socket. `tauri.conf.json` turns the protocol on with an empty
//! static scope; at start-up, before the core starts, [`grant`] adds `<home>/kept/` and
//! `<home>/clips/` of the resolved app home and nothing else: not the app-data folder,
//! and not `staging/`, which holds recordings in flight. Tauri resolves every requested
//! path, links included, before it checks the scope, so a file outside the two folders is
//! refused however it is named.
//!
//! The home is found as `core/escuchito_core/config.py` finds it (`ESCUCHITO_HOME`, else
//! `~/Library/Application Support/escuchito`), so `ESCUCHITO_HOME` profiles play their own
//! audio. A debug build grants nothing without `ESCUCHITO_HOME`: its core runs from
//! source, which refuses the real home (PD-5). `core/tests/test_shell_asset_scope.py` holds the three constants below equal to
//! `config.ENV_HOME`, `config.default_home()` and `Paths.kept_dir` / `Paths.clips_dir`.

use std::ffi::OsStr;
use std::path::{Component, Path, PathBuf};

pub const ENV_HOME: &str = "ESCUCHITO_HOME";
pub const DEFAULT_HOME: &str = "Library/Application Support/escuchito";
pub const GRANTED: [&str; 2] = ["kept", "clips"];

/// Grants the asset protocol read access to the home's `kept/` and `clips/`, and to
/// their subfolders. Grants nothing when the home cannot be placed as the core places it.
pub fn grant(scope: &tauri::scope::fs::Scope) {
    let user_home = std::env::var_os("HOME").map(PathBuf::from);
    let env_home = std::env::var_os(ENV_HOME);
    let Some(home) = resolve_home(env_home.as_deref(), user_home.as_deref(), cfg!(debug_assertions)) else {
        eprintln!("Audio playback is off: {ENV_HOME} must name an absolute folder with no '..' in it \
                   (a debug build needs it set, to a scratch home).");
        return;
    };
    for name in GRANTED {
        let dir = home.join(name);
        if !is_grantable(&dir) {
            eprintln!("Audio playback from {} is off: it is a link or not a folder.", dir.display());
        } else if let Err(error) = scope.allow_directory(&dir, true) {
            eprintln!("Audio playback from {} is off: {error}", dir.display());
        } else if !is_grantable(&dir) {
            // Checked again after the grant: a link swapped in between the check and the
            // grant carried the grant to its target, since `allow_directory` adds the
            // resolved form. `forbid_directory` adds that form too and wins over the grant.
            if let Err(error) = scope.forbid_directory(&dir, true) {
                eprintln!("Audio playback from {} could not be shut off again: {error}", dir.display());
            }
            eprintln!("Audio playback from {} is off: it became a link or not a folder.", dir.display());
        }
    }
}

/// The home `config.load` resolves, or None where the shell could not place it exactly
/// as the core does: a relative path (a debug build starts the core in `core/`), another
/// user's `~name`, a `..` step, or no user home to expand. An empty variable counts as
/// unset, as in `config.load` (`os.environ.get(ENV_HOME) or _DEFAULT_HOME`). In a debug
/// build an unset variable gives None too: the core from source refuses the real home
/// (PD-5), so the shell grants none of it either.
fn resolve_home(env_home: Option<&OsStr>, user_home: Option<&Path>, debug: bool) -> Option<PathBuf> {
    let home = match env_home.filter(|value| !value.is_empty()).map(Path::new) {
        Some(value) => match value.strip_prefix("~") {
            Ok(rest) => user_home?.join(rest),
            Err(_) => value.to_path_buf(),
        },
        None if debug => return None,
        None => user_home?.join(DEFAULT_HOME),
    };
    let exact = home.is_absolute() && !home.components().any(|part| part == Component::ParentDir);
    exact.then_some(home)
}

/// The granted folders of `home` that are a real folder or not there yet (the core makes
/// them at first use). A link is left out: Tauri's `allow_directory` also grants a
/// folder's resolved form, which would carry the grant to the link's target.
#[cfg(test)]
fn grantable(home: &Path) -> Vec<PathBuf> {
    GRANTED.iter().map(|name| home.join(name)).filter(|dir| is_grantable(dir)).collect()
}

/// True when `dir` is a real folder or is not there yet; false for a link or anything else.
fn is_grantable(dir: &Path) -> bool {
    match std::fs::symlink_metadata(dir) {
        Ok(meta) => meta.is_dir(),
        Err(error) => error.kind() == std::io::ErrorKind::NotFound,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn home_is_the_escuchito_home_variable_when_it_is_set() {
        assert_eq!(
            resolve_home(Some(OsStr::new("/Users/someone/scratch/home")), Some(Path::new("/Users/someone")), false),
            Some(PathBuf::from("/Users/someone/scratch/home"))
        );
    }

    #[test]
    fn home_is_the_default_under_the_user_home_when_the_variable_is_unset_or_empty() {
        // config.load: `os.environ.get(ENV_HOME) or _DEFAULT_HOME`, so an empty value counts as unset.
        let default = Some(PathBuf::from("/Users/someone/Library/Application Support/escuchito"));
        assert_eq!(resolve_home(None, Some(Path::new("/Users/someone")), false), default);
        assert_eq!(resolve_home(Some(OsStr::new("")), Some(Path::new("/Users/someone")), false), default);
    }

    #[test]
    fn a_leading_tilde_expands_to_the_user_home_as_expanduser_does() {
        let user = Some(Path::new("/Users/someone"));
        assert_eq!(resolve_home(Some(OsStr::new("~/scratch/home")), user, false), Some(PathBuf::from("/Users/someone/scratch/home")));
        assert_eq!(resolve_home(Some(OsStr::new("~")), user, false), Some(PathBuf::from("/Users/someone")));
    }

    #[test]
    fn a_debug_build_with_the_home_variable_unset_or_empty_grants_nothing() {
        // Plan 5.1 forbids that launch; the core from source refuses the real home (PD-5).
        let user = Some(Path::new("/Users/someone"));
        assert_eq!(resolve_home(None, user, true), None);
        assert_eq!(resolve_home(Some(OsStr::new("")), user, true), None);
        assert_eq!(
            resolve_home(Some(OsStr::new("/Users/someone/scratch/home")), user, true),
            Some(PathBuf::from("/Users/someone/scratch/home"))
        );
    }

    #[test]
    fn a_home_the_shell_cannot_place_exactly_as_the_core_does_grants_nothing() {
        let user = Some(Path::new("/Users/someone"));
        // Relative: a debug build starts the core in core/, so the two would read it from different folders.
        assert_eq!(resolve_home(Some(OsStr::new("scratch/home")), user, false), None);
        // Another user's home: expanduser reads the password database, which the shell does not.
        assert_eq!(resolve_home(Some(OsStr::new("~other/home")), user, false), None);
        // A parent step: the grant must name the folder itself.
        assert_eq!(resolve_home(Some(OsStr::new("/Users/someone/scratch/../home")), user, false), None);
        // No user home to expand or default under.
        assert_eq!(resolve_home(None, None, false), None);
        assert_eq!(resolve_home(Some(OsStr::new("~/home")), None, false), None);
        assert_eq!(resolve_home(Some(OsStr::new("~/home")), Some(Path::new("relative-user")), false), None);
    }

    /// A fresh folder under the test run's temporary folder, removed when dropped.
    struct TempHome(PathBuf);
    impl TempHome {
        fn new(name: &str) -> Self {
            let dir = std::env::temp_dir().join(format!("asset-scope-{}-{name}", std::process::id()));
            let _ = std::fs::remove_dir_all(&dir);
            std::fs::create_dir_all(&dir).unwrap();
            Self(dir)
        }
    }
    impl Drop for TempHome {
        fn drop(&mut self) { let _ = std::fs::remove_dir_all(&self.0); }
    }

    #[test]
    fn the_grant_is_kept_and_clips_of_the_home_whether_or_not_they_exist_yet() {
        let home = TempHome::new("plain");
        std::fs::create_dir(home.0.join("kept")).unwrap();
        std::fs::create_dir(home.0.join("staging")).unwrap();
        assert_eq!(grantable(&home.0), vec![home.0.join("kept"), home.0.join("clips")]);
    }

    #[cfg(unix)]
    #[test]
    fn a_link_or_a_plain_file_in_place_of_a_granted_folder_is_left_out() {
        // Tauri's allow_directory also grants the folder's resolved form, so a link would
        // carry the grant to its target: here, the staging folder of recordings in flight.
        let home = TempHome::new("links");
        std::fs::create_dir(home.0.join("staging")).unwrap();
        std::os::unix::fs::symlink(home.0.join("staging"), home.0.join("kept")).unwrap();
        std::fs::write(home.0.join("clips"), b"not a folder").unwrap();
        assert_eq!(grantable(&home.0), Vec::<PathBuf>::new());
    }

    #[cfg(unix)]
    #[test]
    fn a_folder_that_became_a_link_is_no_longer_grantable() {
        // The check grant() makes again after allow_directory.
        let home = TempHome::new("swap");
        std::fs::create_dir(home.0.join("staging")).unwrap();
        std::fs::create_dir(home.0.join("kept")).unwrap();
        assert!(is_grantable(&home.0.join("kept")));
        std::fs::remove_dir(home.0.join("kept")).unwrap();
        std::os::unix::fs::symlink(home.0.join("staging"), home.0.join("kept")).unwrap();
        assert!(!is_grantable(&home.0.join("kept")));
    }
}
