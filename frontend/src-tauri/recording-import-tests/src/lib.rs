//! Exercise the production decoder and recovery path without audio devices or a GUI.
#![cfg(test)]

#[path = "../../src/recording_decoder.rs"]
mod recording_decoder;
#[path = "../../src/recording_import/session.rs"]
mod recording_session;
#[path = "../../src/audio/source_archive.rs"]
mod source_archive;
#[path = "../../src/audio/durable_capture.rs"]
pub mod durable_capture;

mod audio {
    pub use crate::durable_capture;
}
