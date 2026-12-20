//! One user-visible Windows startup preference. The only allowed command
//! is this installation's own executable in its Trelis-only mode.
use std::{io, os::windows::ffi::OsStrExt, path::Path, ptr};
use windows_sys::Win32::{
    Foundation::{ERROR_FILE_NOT_FOUND, ERROR_SUCCESS},
    System::Registry::{RegDeleteKeyValueW, RegGetValueW, RegSetKeyValueW, HKEY_CURRENT_USER, REG_SZ, RRF_RT_REG_SZ},
};

const STARTUP: &str = r"Software\Microsoft\Windows\CurrentVersion\Run";
const NAME: &str = "Oats Trelis";

fn wide(value: &str) -> Vec<u16> { value.encode_utf16().chain(Some(0)).collect() }

fn command(exe: &Path) -> io::Result<Vec<u16>> {
    let mut value = vec![b'"' as u16];
    value.extend(exe.as_os_str().encode_wide());
    value.extend(wide(&format!("\" {}", super::ARG)));
    if !exe.is_absolute() || value.len() > 260 {
        return Err(io::Error::other("The Oats path is unavailable or too long for Windows startup."));
    }
    Ok(value)
}

fn check(status: u32) -> io::Result<()> {
    if status == ERROR_SUCCESS { Ok(()) } else { Err(io::Error::from_raw_os_error(status as i32)) }
}

pub(crate) fn preference(change: Option<bool>) -> io::Result<bool> {
    let key = wide(STARTUP);
    let name = wide(NAME);
    let expected = command(&std::env::current_exe()?)?;
    let mut current = [0u16; 261];
    let mut size = std::mem::size_of_val(&current) as u32;
    let status = unsafe { RegGetValueW(HKEY_CURRENT_USER, key.as_ptr(), name.as_ptr(), RRF_RT_REG_SZ,
        ptr::null_mut(), current.as_mut_ptr().cast(), &mut size) };
    let enabled = status != ERROR_FILE_NOT_FOUND;
    if enabled {
        check(status)?;
        if current.get(..size as usize / 2) != Some(expected.as_slice()) {
            return Err(io::Error::other("Another installation owns the Oats Trelis startup entry."));
        }
    }
    match change {
        Some(true) if !enabled => {
            check(unsafe { RegSetKeyValueW(HKEY_CURRENT_USER, key.as_ptr(), name.as_ptr(),
                REG_SZ, expected.as_ptr().cast(), (expected.len() * 2) as u32) })?;
            Ok(true)
        }
        Some(false) if enabled => {
            check(unsafe { RegDeleteKeyValueW(HKEY_CURRENT_USER, key.as_ptr(), name.as_ptr()) })?;
            Ok(false)
        }
        _ => Ok(enabled),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn startup_uses_only_the_quoted_current_binary_and_fixed_flag() {
        let path = Path::new(r"C:\Users\Oats User\xx.exe");
        assert_eq!(command(path).unwrap(), wide(r#""C:\Users\Oats User\xx.exe" --warm-trelis"#));
        assert!(command(Path::new("xx.exe")).is_err());
        assert!(command(&path.join("x".repeat(260))).is_err());
    }
}
