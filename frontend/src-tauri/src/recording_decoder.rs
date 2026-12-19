//! Import one local recording without buffering the entire call in memory.
use anyhow::{ensure, Context, Result};
use rubato::{FftFixedInOut, Resampler};
use std::fs::File;
use std::io::{BufWriter, ErrorKind, Seek, Write};
use std::path::Path;
use symphonia::core::audio::SampleBuffer;
use symphonia::core::errors::Error;
use symphonia::core::io::MediaSourceStream;
use symphonia::core::probe::Hint;
use tempfile::NamedTempFile;

const RATE: u32 = 16_000;
const MAX_SECONDS: u64 = 8 * 3600;
pub(crate) const EXTENSIONS: &[&str] = &["wav", "m4a", "mp4", "mp3", "flac", "ogg", "aac"];

/// Create a new mono PCM16 WAV and return its exact sample count. The caller
/// owns the destination path. Never replace an existing file, even the input.
pub(crate) fn decode_recording(source: &Path, destination: &Path) -> Result<u64, String> {
    decode(source, destination).map_err(|err| format!("{err:#}"))
}

fn decode(source: &Path, destination: &Path) -> Result<u64> {
    let ext = source.extension().and_then(|e| e.to_str()).unwrap_or_default().to_ascii_lowercase();
    ensure!(
        EXTENSIONS.contains(&ext.as_str()),
        "Choose a WAV, M4A, MP4, MP3, FLAC, OGG or AAC recording."
    );
    ensure!(source.is_file(), "Choose a readable recording file.");
    let file = File::open(source).context("Cannot open the selected recording")?;
    let mut hint = Hint::new();
    hint.with_extension(&ext);
    let stream = MediaSourceStream::new(Box::new(file), Default::default());
    let mut format = symphonia::default::get_probe()
        .format(&hint, stream, &Default::default(), &Default::default())
        .context("Unrecognized audio format. Try exporting the recording as WAV")?
        .format;
    let (id, expected, mut decoder) = format.tracks().iter().find_map(|track| {
        symphonia::default::get_codecs()
            .make(&track.codec_params, &Default::default())
            .ok()
            .map(|codec| (track.id, track.codec_params.n_frames, codec))
    }).context("No supported audio track found. Try exporting the recording as WAV")?;

    let mut temp = NamedTempFile::new_in(destination.parent().context("Missing import folder")?)?;
    let mut output = BufWriter::new(temp.as_file_mut());
    output.write_all(&[0; 44])?;
    let mut converter = None;
    let mut frames = 0u64;
    let mut rate = 0;
    loop {
        let packet = match format.next_packet() {
            Ok(packet) => packet,
            Err(Error::IoError(err)) if err.kind() == ErrorKind::UnexpectedEof => break,
            Err(err) => return Err(err).context("Cannot read the recording"),
        };
        if packet.track_id() != id {
            continue;
        }
        let decoded = decoder.decode(&packet).context("Cannot decode the audio track")?;
        let spec = *decoded.spec();
        let channels = spec.channels.count();
        ensure!((1..=8).contains(&channels), "Unsupported number of audio channels.");
        if rate == 0 {
            // HE-AAC can decode at half the container's declared rate.
            rate = spec.rate;
            ensure!((4_000..=192_000).contains(&rate), "Unsupported audio sample rate.");
            if rate != RATE {
                converter = Some(Converter::new(rate)?);
            }
        }
        ensure!(spec.rate == rate, "The sample rate changes during this recording.");
        let mut buffer = SampleBuffer::<f32>::new(decoded.capacity() as u64, spec);
        buffer.copy_interleaved_ref(decoded);
        frames += (buffer.samples().len() / channels) as u64;
        ensure!(frames <= MAX_SECONDS * rate as u64, "Choose a recording of 8 hours or less.");
        for frame in buffer.samples().chunks_exact(channels) {
            let mono = frame.iter().sum::<f32>() / channels as f32;
            ensure!(mono.is_finite(), "The recording contains invalid audio samples.");
            if let Some(converter) = &mut converter {
                converter.input.push(mono);
                if converter.input.len() == converter.block {
                    converter.process(&mut output, u64::MAX)?;
                }
            } else {
                write_sample(&mut output, mono)?;
            }
        }
    }
    ensure!(frames > 0, "The recording contains no audio.");
    if ext == "wav" {
        ensure!(!expected.is_some_and(|n| frames < n), "The WAV recording is incomplete.");
    }
    let samples = (frames * RATE as u64 + rate as u64 / 2) / rate as u64;
    ensure!(samples > 0, "The recording is too short.");
    if let Some(mut converter) = converter {
        // Flush the partial input block and the delayed tail, with no added silence.
        while converter.written < samples {
            converter.input.resize(converter.block, 0.0);
            converter.process(&mut output, samples)?;
        }
    }
    output.rewind()?;
    output.write_all(&wav_header(RATE, 1, samples as u32 * 2))?;
    output.flush()?;
    drop(output);
    temp.as_file().sync_all()?;
    temp.persist_noclobber(destination).map_err(|err| err.error)?;
    Ok(samples)
}

fn write_sample(out: &mut impl Write, sample: f32) -> std::io::Result<()> {
    out.write_all(&((sample * 32768.0).round() as i16).to_le_bytes())
}

// Preserve filter state across codec packets and remove the FFT filter's delay.
struct Converter {
    resampler: FftFixedInOut<f32>,
    input: Vec<f32>,
    output: Vec<Vec<f32>>,
    block: usize,
    skip: usize,
    written: u64,
}

impl Converter {
    fn new(rate: u32) -> Result<Self> {
        let resampler = FftFixedInOut::<f32>::new(rate as usize, RATE as usize, 2048, 1)?;
        let block = resampler.input_frames_next();
        Ok(Self {
            input: Vec::with_capacity(block),
            output: resampler.output_buffer_allocate(true),
            block,
            skip: resampler.output_delay(),
            written: 0,
            resampler,
        })
    }

    fn process(&mut self, out: &mut impl Write, limit: u64) -> Result<()> {
        let (_, len) = self.resampler.process_into_buffer(&[&self.input], &mut self.output, None)?;
        self.input.clear();
        let start = self.skip.min(len);
        self.skip -= start;
        for &sample in &self.output[0][start..len] {
            if self.written == limit {
                break;
            }
            write_sample(out, sample)?;
            self.written += 1;
        }
        Ok(())
    }
}

fn wav_header(rate: u32, channels: u16, bytes: u32) -> [u8; 44] {
    let mut header = [0; 44];
    header[..4].copy_from_slice(b"RIFF");
    header[4..8].copy_from_slice(&(36 + bytes).to_le_bytes());
    header[8..16].copy_from_slice(b"WAVEfmt ");
    header[16..20].copy_from_slice(&16u32.to_le_bytes());
    header[20..22].copy_from_slice(&1u16.to_le_bytes());
    header[22..24].copy_from_slice(&channels.to_le_bytes());
    header[24..28].copy_from_slice(&rate.to_le_bytes());
    header[28..32].copy_from_slice(&(rate * channels as u32 * 2).to_le_bytes());
    header[32..34].copy_from_slice(&(channels * 2).to_le_bytes());
    header[34..36].copy_from_slice(&16u16.to_le_bytes());
    header[36..40].copy_from_slice(b"data");
    header[40..44].copy_from_slice(&bytes.to_le_bytes());
    header
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn preserves_pcm_and_never_overwrites_an_existing_file() {
        let dir = tempfile::tempdir().unwrap();
        let source = dir.path().join("बैठक.WAV");
        let dest = dir.path().join("imported.wav");
        let mut bytes = wav_header(RATE, 1, 10).to_vec();
        bytes.extend([i16::MIN, -1, 0, 1, i16::MAX].into_iter().flat_map(i16::to_le_bytes));
        fs::write(&source, &bytes).unwrap();
        assert_eq!(decode_recording(&source, &dest).unwrap(), 5);
        assert_eq!(fs::read(&dest).unwrap(), bytes);
        assert!(decode_recording(&source, &source).is_err());
        assert_eq!(fs::read(&source).unwrap(), bytes);
    }

    #[test]
    fn mixes_both_channels_and_keeps_a_partial_final_block() {
        let dir = tempfile::tempdir().unwrap();
        let source = dir.path().join("stereo.wav");
        let dest = dir.path().join("out.wav");
        for (rate, frames) in [(44_100u32, 44_137u32), (48_000, 48_063), (8_000, 207)] {
            let mut bytes = wav_header(rate, 2, frames * 4).to_vec();
            for _ in 0..frames {
                bytes.extend(12_000i16.to_le_bytes());
                bytes.extend(4_000i16.to_le_bytes());
            }
            fs::write(&source, &bytes).unwrap();
            let expected = (frames as f64 * RATE as f64 / rate as f64).round() as u64;
            assert_eq!(decode_recording(&source, &dest).unwrap(), expected);
            let wav = fs::read(&dest).unwrap();
            assert_eq!(wav[..44], wav_header(RATE, 1, expected as u32 * 2));
            assert_eq!(wav.len(), 44 + expected as usize * 2);
            for index in [100, expected as usize - 100] {
                let i = 44 + 2 * index;
                let sample = i16::from_le_bytes([wav[i], wav[i + 1]]);
                assert!((sample - 8000).abs() < 100, "sample {index} was {sample}");
            }
            fs::remove_file(&dest).unwrap();
        }
    }

    #[test]
    fn imports_m4a_using_the_decoded_sample_rate() {
        let dir = tempfile::tempdir().unwrap();
        let source = dir.path().join("call.m4a");
        fs::write(&source, include_bytes!("../tests/fixtures/he_aac_48k_5s.m4a")).unwrap();
        let samples = decode_recording(&source, &dir.path().join("call.wav")).unwrap();
        assert!((76_000..=84_000).contains(&samples), "{samples} samples");
    }

    #[test]
    fn invalid_files_leave_no_partial_output() {
        let dir = tempfile::tempdir().unwrap();
        let source = dir.path().join("damaged.wav");
        let dest = dir.path().join("out.wav");
        let mut truncated = wav_header(RATE, 1, 64_000).to_vec();
        truncated.resize(8_044, 0);
        for bytes in [vec![0; 40], wav_header(RATE, 1, 0).to_vec(), truncated] {
            fs::write(&source, &bytes).unwrap();
            assert!(decode_recording(&source, &dest).is_err());
            assert_eq!(fs::read(&source).unwrap(), bytes);
            assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
        }
        assert!(decode_recording(dir.path(), &dest).is_err());
        assert!(decode_recording(&dir.path().join("missing.mp3"), &dest).is_err());
    }
}
