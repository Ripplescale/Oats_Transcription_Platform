//! Per-user, opt-in Trelis login agent. The system's registration is the
//! preference: a change in Login Items must never be undone on app startup.

use objc::{
    class, msg_send,
    rc::autoreleasepool,
    runtime::{Class, Object, BOOL, YES},
    sel, sel_impl,
};
use std::ffi::{CStr, CString, OsStr};
use std::path::Path;

pub(crate) const ARG: &str = "--warm-trelis";
const PLIST: &str = "com.sttapp.local.trelis.plist";

// The Mac bundle targets macOS 15+. Referencing the class symbol keeps the
// framework linked even when the release linker strips unused dylibs.
#[link(name = "ServiceManagement", kind = "framework")]
extern "C" {
    #[link_name = "OBJC_CLASS_$_SMAppService"]
    static APP_SERVICE: Class;
}

#[derive(Clone, Copy, Debug, serde::Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Status {
    NotRegistered,
    Enabled,
    RequiresApproval,
    NotFound,
}

impl Status {
    fn from_native(value: isize) -> Result<Self, String> {
        match value {
            0 => Ok(Self::NotRegistered),
            1 => Ok(Self::Enabled),
            2 => Ok(Self::RequiresApproval),
            3 => Ok(Self::NotFound),
            _ => Err(format!("Unknown macOS login item status ({value}).")),
        }
    }

    fn should_change(self, enabled: bool) -> bool {
        matches!(
            (self, enabled),
            (Self::NotRegistered, true) | (Self::Enabled | Self::RequiresApproval, false)
        )
    }
}

pub(crate) fn status() -> Result<Status, String> {
    login_item(None)
}

pub(crate) fn set_enabled(enabled: bool) -> Result<Status, String> {
    login_item(Some(enabled))
}

pub(crate) fn open_login_items() -> Result<(), String> {
    // SAFETY: +openSystemSettingsLoginItems takes no arguments and returns void.
    autoreleasepool(|| unsafe {
        let _: () = msg_send![&APP_SERVICE, openSystemSettingsLoginItems];
    });
    Ok(())
}

fn bundled_agent(exe: &Path) -> bool {
    let Some(app) = exe.ancestors().nth(3) else {
        return false;
    };
    app.extension() == Some(OsStr::new("app"))
        && exe == app.join("Contents/MacOS/xx")
        && app
            .join("Contents/Library/LaunchAgents")
            .join(PLIST)
            .is_file()
}

fn login_item(request: Option<bool>) -> Result<Status, String> {
    let exe = std::env::current_exe().map_err(|e| format!("Could not locate Oats. {e}"))?;
    if !bundled_agent(&exe) {
        return Ok(Status::NotFound);
    }

    // SAFETY: These selectors and types match SMAppService.h. The service,
    // NSStrings and optional NSError are borrowed only within this pool.
    autoreleasepool(|| unsafe {
        let filename = CString::new(PLIST).expect("valid plist filename");
        let name: *mut Object =
            msg_send![class!(NSString), stringWithUTF8String: filename.as_ptr()];
        if name.is_null() {
            return Err("Could not load the Oats login item name.".into());
        }
        let service: *mut Object = msg_send![&APP_SERVICE, agentServiceWithPlistName: name];
        if service.is_null() {
            return Ok(Status::NotFound);
        }
        let current = Status::from_native(msg_send![service, status])?;
        let Some(enabled) = request.filter(|&value| current.should_change(value)) else {
            return Ok(current);
        };

        let mut error: *mut Object = std::ptr::null_mut();
        let error_out: *mut *mut Object = &mut error;
        let success: BOOL = if enabled {
            msg_send![service, registerAndReturnError: error_out]
        } else {
            msg_send![service, unregisterAndReturnError: error_out]
        };
        let updated = Status::from_native(msg_send![service, status])?;
        // macOS may require approval, or the user may have changed the setting
        // concurrently. Report the current system state in either case.
        if success == YES || (updated != Status::NotFound && !updated.should_change(enabled)) {
            return Ok(updated);
        }

        // msg_send! dereferences the receiver even for nil Objective-C objects.
        let reason = "macOS could not change the Oats login item.";
        if error.is_null() {
            return Err(reason.into());
        }
        let message: *mut Object = msg_send![error, localizedDescription];
        if message.is_null() {
            return Err(reason.into());
        }
        let text: *const std::os::raw::c_char = msg_send![message, UTF8String];
        if text.is_null() {
            return Err(reason.into());
        }
        Err(format!(
            "{reason} {}",
            CStr::from_ptr(text).to_string_lossy()
        ))
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn changes_require_a_new_preference_and_respect_system_approval() {
        use Status::*;
        assert!(NotRegistered.should_change(true));
        assert!(!NotRegistered.should_change(false));
        for status in [Enabled, RequiresApproval] {
            assert!(!status.should_change(true));
            assert!(status.should_change(false));
        }
        assert!(!NotFound.should_change(true));
        assert!(!NotFound.should_change(false));
        assert!(Status::from_native(4).is_err());
    }

    #[test]
    fn cargo_test_binary_cannot_register_a_login_item() {
        assert_eq!(status().unwrap(), Status::NotFound);
    }
}
