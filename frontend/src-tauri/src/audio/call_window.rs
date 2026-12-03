//! Read explicit active-speaker indicators in Windows Teams and Zoom desktop meeting windows.
//! The watcher owns its COM apartment and never runs on the recorder thread.
use std::{collections::BTreeSet, fs::OpenOptions, io::Write, path::PathBuf, thread, time::{Duration, Instant}};
use windows::{core::Interface, Win32::{Foundation::HWND, System::Com::*, UI::Accessibility::*}};
use windows_sys::Win32::{Foundation::{CloseHandle, HWND as RawWindow, LPARAM}, System::Threading::*,
    UI::WindowsAndMessaging::{EnumWindows, GetWindowTextW, GetWindowThreadProcessId, IsWindowVisible}};

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum App { Teams, Zoom }

fn app_for_window(process: &str, title: &str) -> Option<App> {
    let title = title.to_lowercase();
    match process {
        "ms-teams.exe" | "teams.exe" if title.contains("microsoft teams") && !title.starts_with("chat |") => Some(App::Teams),
        "zoom.exe" if title.contains("zoom meeting") || title.contains("zoom webinar") || title == "zoom workplace" => Some(App::Zoom),
        _ => None,
    }
}

unsafe extern "system" fn collect_window(hwnd: RawWindow, data: LPARAM) -> i32 {
    if IsWindowVisible(hwnd) == 0 { return 1; }
    let mut title = [0u16; 512];
    let length = GetWindowTextW(hwnd, title.as_mut_ptr(), title.len() as i32);
    if length <= 0 { return 1; }
    let title = String::from_utf16_lossy(&title[..length as usize]);
    let lower = title.to_lowercase();
    if !lower.contains("microsoft teams") && !lower.contains("zoom") { return 1; }
    let mut pid = 0;
    GetWindowThreadProcessId(hwnd, &mut pid);
    let process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
    if process.is_null() { return 1; }
    let mut path = [0u16; 1024];
    let mut size = path.len() as u32;
    let ok = QueryFullProcessImageNameW(process, 0, path.as_mut_ptr(), &mut size);
    CloseHandle(process);
    if ok != 0 {
        let path = String::from_utf16_lossy(&path[..size as usize]).to_lowercase();
        if let Some(app) = app_for_window(path.rsplit('\\').next().unwrap_or(""), &title) {
            (*(data as *mut Vec<(HWND, App)>)).push((HWND(hwnd), app));
        }
    }
    1
}

fn person(text: &str) -> Option<String> {
    let text = text.trim();
    let lower = text.to_lowercase();
    if text.is_empty() || text.chars().count() > 80 || !text.chars().any(char::is_alphabetic)
        || text.chars().any(char::is_control) || text.contains([':', '!', '?']) || text.split_whitespace().count() > 8
        || matches!(lower.as_str(), "you" | "me" | "active speaker" | "someone")
        || ["(you)", "(me)", "myself video", "(host, me)"].iter().any(|tag| lower.contains(tag)) { return None; }
    Some(text.to_owned())
}

fn explicit_name(app: App, label: &str) -> Option<String> {
    let parts: Vec<_> = label.split(',').map(str::trim).collect();
    if app == App::Zoom && parts.iter().any(|p| p.eq_ignore_ascii_case("active speaker"))
        && parts.iter().any(|p| p.to_ascii_lowercase().starts_with("computer audio")) {
        return person(parts[0]);
    }
    for prefix in ["Talking:", "Active speaker:", "Now speaking:"] {
        if label.get(..prefix.len()).is_some_and(|s| s.eq_ignore_ascii_case(prefix)) {
            return person(&label[prefix.len()..]);
        }
    }
    if app == App::Teams {
        for suffix in [" is speaking", ", speaking", " is talking", ", talking"] {
            if label.to_ascii_lowercase().ends_with(suffix) {
                return person(&label[..label.len()-suffix.len()]);
            }
        }
    }
    None
}

type Reading = (isize, App, String);
unsafe fn read_window(ui: &IUIAutomation, window: HWND, app: App) -> windows::core::Result<Option<BTreeSet<String>>> {
    let root = ui.ElementFromHandle(window)?;
    if app == App::Teams {
        // A regular Teams chat is not a call, even if it contains speaking-related text.
        let condition = ui.CreatePropertyCondition(UIA_AutomationIdPropertyId, &"hangup-button".into())?;
        if root.FindFirst(TreeScope_Descendants, &condition).is_err() { return Ok(None); }
    }
    let cache = ui.CreateCacheRequest()?;
    for property in [UIA_ControlTypePropertyId, UIA_NamePropertyId, UIA_HelpTextPropertyId, UIA_IsOffscreenPropertyId] {
        cache.AddProperty(property)?;
    }
    let mut types = vec![UIA_MenuItemControlTypeId, UIA_ListItemControlTypeId, UIA_TabItemControlTypeId,
                         UIA_TabControlTypeId, UIA_GroupControlTypeId, UIA_ButtonControlTypeId];
    if app == App::Zoom { types.push(UIA_TextControlTypeId); }
    let mut filter = ui.CreatePropertyCondition(UIA_ControlTypePropertyId, &types[0].0.into())?;
    for kind in &types[1..] {
        let other = ui.CreatePropertyCondition(UIA_ControlTypePropertyId, &kind.0.into())?;
        filter = ui.CreateOrCondition(&filter, &other)?;
    }
    let elements = root.FindAllBuildCache(TreeScope_Descendants, &filter, &cache)?;
    let count = elements.Length()?;
    if count > 750 { return Ok(Some(BTreeSet::new())); }
    let walker = ui.ControlViewWalker()?;
    let mut names = BTreeSet::new();
    let mut zoom_tile = false;
    let title = root.CurrentName()?.to_string().to_lowercase();
    let zoom_meeting = app == App::Zoom && (title.contains("zoom meeting") || title.contains("zoom webinar"));
    for index in 0..count {
        let el = elements.GetElement(index)?;
        if el.CachedIsOffscreen()?.as_bool() { continue; }
        let kind = el.CachedControlType()?;
        let name = el.CachedName()?.to_string();
        let help = el.CachedHelpText()?.to_string();
        if kind == UIA_TextControlTypeId {
            if zoom_meeting && name.to_ascii_lowercase().starts_with("talking:") {
                let mut node = el;
                let mut in_content = false;
                for _ in 0..8 {
                    let id = node.CurrentAutomationId()?.to_string().to_lowercase();
                    let class = node.CurrentClassName()?.to_string().to_lowercase();
                    if ["caption", "transcript", "chat"].iter().any(|s| id.contains(s) || class.contains(s)) {
                        in_content = true;
                        break;
                    }
                    let Ok(parent) = walker.GetParentElement(&node) else { break; };
                    node = parent;
                }
                if !in_content {
                    if let Some(found) = explicit_name(app, &name) { names.insert(found); }
                }
            }
            continue;
        }
        for label in [&name, &help] {
            if app == App::Zoom && label.to_ascii_lowercase().contains(", computer audio ") { zoom_tile = true; }
            if let Some(found) = explicit_name(app, label) { names.insert(found); }
        }
        if app == App::Teams && kind == UIA_MenuItemControlTypeId
            && name.to_ascii_lowercase().contains("context menu") && !name.to_ascii_lowercase().contains("myself video") {
            if let Ok(child) = walker.GetLastChildElement(&el) {
                let class_name = child.CurrentClassName()?.to_string();
                if class_name.split_whitespace().any(|s| s == "vdi-frame-occlusion") {
                    if let Some(found) = name.split(',').next().and_then(person) { names.insert(found); }
                }
            }
        }
    }
    Ok((app == App::Teams || zoom_tile || zoom_meeting).then_some(names))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn names_come_from_an_active_marker_on_a_supported_client() {
        assert_eq!(app_for_window("ms-teams.exe", "Planning | Microsoft Teams"), Some(App::Teams));
        assert_eq!(app_for_window("chrome.exe", "Planning | Microsoft Teams"), None);
        assert_eq!(app_for_window("ms-teams.exe", "Chat | Dana | Microsoft Teams"), None);
        assert_eq!(explicit_name(App::Teams, "अनन्या is speaking").as_deref(), Some("अनन्या"));
        assert_eq!(explicit_name(App::Zoom, "Dana, Computer audio unmuted, Active speaker").as_deref(), Some("Dana"));
        for label in ["Dana, Computer audio unmuted", "Dana (me), Computer audio unmuted, Active speaker"] {
            assert!(explicit_name(App::Zoom, label).is_none());
        }
        for label in ["Priya, Unmuted", "Not speaking", "You are muted", "Myself video, Ana is speaking"] {
            assert!(explicit_name(App::Teams, label).is_none());
        }
    }

    #[test]
    #[ignore = "requires the synthetic Teams, overlapping Teams and Zoom windows on an interactive Windows desktop"]
    fn reads_synthetic_windows_via_uia() {
        let handles = std::env::var("OATS_QA_SPEAKER_WINDOWS").unwrap();
        let handles: Vec<_> = handles.split(',').map(|n| HWND(n.parse::<isize>().unwrap() as _)).collect();
        assert_eq!(handles.len(), 3);
        unsafe {
            CoInitializeEx(None, COINIT_MULTITHREADED).ok().unwrap();
            let ui: IUIAutomation = CoCreateInstance(&CUIAutomation8, None, CLSCTX_INPROC_SERVER).unwrap();
            for (i, (app, expected)) in [
                (App::Teams, vec!["Priya"]), (App::Teams, vec!["Ana", "Priya"]), (App::Zoom, vec!["Dev"]),
            ].into_iter().enumerate() {
                let window = ui.ElementFromHandle(handles[i]).unwrap();
                assert_eq!(window.CurrentName().unwrap().to_string(), "Oats synthetic speaker QA");
                let names = read_window(&ui, handles[i], app).unwrap().unwrap();
                assert_eq!(names.into_iter().collect::<Vec<_>>(), expected);
            }
            drop(ui);
            CoUninitialize();
        }
    }
}

unsafe fn sample(ui: &IUIAutomation) -> Option<Reading> {
    let mut windows = Vec::<(HWND, App)>::new();
    if EnumWindows(Some(collect_window), &mut windows as *mut _ as isize) == 0 { return None; }
    let mut match_window = None;
    for (window, app) in windows {
        // A second meeting or a window which cannot be read makes attribution ambiguous.
        let Some(names) = read_window(ui, window, app).ok()? else { continue; };
        if match_window.is_some() || names.len() != 1 { return None; }
        match_window = Some((window.0 as isize, app, names.into_iter().next()?));
    }
    match_window
}

/// Clock returns (capture seconds, paused) and ends when this specific recording stops.
pub fn watch(directory: PathBuf, clock: impl Fn() -> Option<(f64, bool)> + Send + 'static) {
    let _ = thread::Builder::new().name("meeting-speaker-indicator".into()).spawn(move || unsafe {
        if CoInitializeEx(None, COINIT_MULTITHREADED).is_err() { return; }
        struct Apartment;
        impl Drop for Apartment { fn drop(&mut self) { unsafe { CoUninitialize() } } }
        let _apartment = Apartment;
        let Ok(ui) = CoCreateInstance::<_, IUIAutomation>(&CUIAutomation8, None, CLSCTX_INPROC_SERVER) else { return; };
        if let Ok(settings) = ui.cast::<IUIAutomation2>() {
            let _ = settings.SetConnectionTimeout(350);
            let _ = settings.SetTransactionTimeout(350);
        }
        let mut file = None;
        let mut previous: Option<(f64, Reading)> = None;
        while let Some((_, paused)) = clock() {
            let began = Instant::now();
            let reading = if paused { None } else { sample(&ui) };
            let Some((now, paused)) = clock() else { break; };
            let current = reading.filter(|_| !paused && began.elapsed() < Duration::from_millis(850));
            if let (Some((start, before)), Some(after)) = (&previous, &current) {
                if before == after && now > *start && now-start <= 1.6 {
                    let writer = match file.as_mut() {
                        Some(writer) => writer,
                        None => {
                            let Ok(writer) = OpenOptions::new().create_new(true).write(true).open(directory.join("call-speakers.jsonl")) else { break; };
                            file.insert(writer)
                        }
                    };
                    let app = match after.1 { App::Teams => "Teams", App::Zoom => "Zoom" };
                    let row = serde_json::json!({"start":start,"end":now,"app":app,"name":after.2});
                    if writeln!(writer, "{row}").is_err() { break; }
                }
            }
            previous = current.map(|r| (now, r));
            thread::sleep(Duration::from_millis(400));
        }
    });
}
