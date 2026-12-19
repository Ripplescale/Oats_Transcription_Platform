//! Startup preparation is optional. Active capture and inference never pass
//! through these checks and must never be evicted under memory pressure.
use std::time::Duration;

const GIB: u64 = 1024 * 1024 * 1024;
const LOW_MEMORY: u64 = 16 * GIB;
const START_HEADROOM: u64 = 8 * GIB;
const KEEP_HEADROOM: u64 = 4 * GIB;
pub(crate) const IDLE_LIMIT: Duration = Duration::from_secs(10 * 60);

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Mode {
    OnDemand,
    KeepRecent,
    Preload,
}

fn choose(total: u64, available: u64, on_demand: bool) -> Mode {
    // A failed memory query reports zero. Be conservative in that case.
    if on_demand || total <= LOW_MEMORY || available < KEEP_HEADROOM {
        Mode::OnDemand
    } else if available < START_HEADROOM {
        Mode::KeepRecent
    } else {
        Mode::Preload
    }
}

pub(crate) fn current() -> Mode {
    let mut system = sysinfo::System::new();
    system.refresh_memory();
    choose(system.total_memory(), system.available_memory(),
        std::env::var_os("OATS_LOW_MEMORY").as_deref() == Some(std::ffi::OsStr::new("1")))
}

impl Mode {
    pub(crate) fn idle_limit(&self) -> Duration {
        if *self == Self::OnDemand { Duration::ZERO } else { IDLE_LIMIT }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn smaller_devices_do_not_preload_even_on_an_empty_desktop() {
        for gib in [0, 4, 8, 12, 16] {
            assert_eq!(choose(gib * GIB, gib * GIB, false), Mode::OnDemand);
        }
        assert_eq!(choose(32 * GIB, 20 * GIB, true).idle_limit(), Duration::ZERO);
    }

    #[test]
    fn keep_an_idle_model_only_while_there_is_headroom() {
        let mode = |available| choose(32 * GIB, available, false);
        assert_eq!(mode(8 * GIB), Mode::Preload);
        assert_eq!(mode(8 * GIB - 1), Mode::KeepRecent);
        assert_eq!(mode(4 * GIB).idle_limit(), IDLE_LIMIT);
        assert_eq!(mode(4 * GIB - 1).idle_limit(), Duration::ZERO);
    }
}
