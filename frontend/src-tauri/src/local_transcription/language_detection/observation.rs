//! Accumulate independent evidence along the capture clock. This file is separate
//! from the one-time saved-audio decision. The live controller consumes the
//! confirmed switch history independently of short-lived display suggestions.
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{fs, io::{ErrorKind, Read, Write}, path::Path};

const MAX_EVIDENCE_AGE: f64 = 60.0;
const CONFIDENCE: f64 = 0.95;
const MARGIN: f64 = 0.25;
// A brief undecided stretch is common in code-switched speech. Only a return
// to the preferred model can bridge it, and only on the recording clock.
const RETURN_VOTE_SECONDS: f64 = 30.0;
const DEFAULT_LANGUAGE: &str = "hinglish";
// A switch uses about 90 bytes. The original 8 KiB limit cannot accommodate
// longer multilingual calls. Keep a hard bound when reading session files.
const MAX_RECORD_BYTES: usize = 2 * 1024 * 1024;

#[derive(Clone, Debug, Serialize, Deserialize)]
struct LanguageSwitch {
    language: String,
    start_seconds: f64,
    confirmed_at_seconds: f64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct Evidence {
    language: String,
    confidence: f64,
    margin: f64,
    voiced_seconds: f64,
    evidence_windows: u32,
    // Older suggestion-only records did not retain speech boundaries. Do
    // not infer a backfill point from them, even on the second check.
    first_start_seconds: Option<f64>,
    last_end_seconds: f64,
    vote_cursor: Option<f64>,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
pub(super) struct Observation {
    pub(super) cursor_seconds: f64,
    candidate: Option<Evidence>,
    unresolved_start: Option<f64>,
    // Boundary hint only. Never count this window toward either strong vote.
    onset_hint: Option<(String, f64)>,
    suggestion: Option<Evidence>,
    #[serde(default)]
    switches: Vec<LanguageSwitch>,
    #[serde(default)]
    align_after_early: bool,
    pub(super) complete: bool,
}

impl Observation {
    /// If the UI slept through a long recording, the last two independent
    /// windows can settle its final suggestion without draining old audio.
    pub(super) fn limit_final_backlog(&mut self, audio_end: f64) {
        let start = audio_end - 24.0;
        if start > self.cursor_seconds {
            self.align_after_early = false;
            self.unresolved_start = None;
            self.cursor_seconds = start;
            self.onset_hint = None;
            self.candidate = None;
            if self.suggestion.as_ref().is_some_and(|e| start - e.last_end_seconds > MAX_EVIDENCE_AGE) {
                self.suggestion = None;
            }
        }
    }

    pub(super) fn status(&self, phase: &str) -> Value {
        let state = if self.complete { "stopped" } else if self.suggestion.is_some() && phase == "monitoring" { "suggested" } else { phase };
        let mut status = json!({
            "state": state,
            "cursor_seconds": self.cursor_seconds,
            "switches": self.switches,
        });
        if let Some(last) = self.switches.last() {
            status["confirmed_language"] = json!(last.language);
            status["switch_start_seconds"] = json!(last.start_seconds);
            status["confirmed_at_seconds"] = json!(last.confirmed_at_seconds);
        }
        if let Some(e) = &self.suggestion {
            status["language"] = json!(e.language);
            status["confidence"] = json!(e.confidence);
            status["margin"] = json!(e.margin);
            status["voiced_seconds"] = json!(e.voiced_seconds);
            status["evidence_windows"] = json!(e.evidence_windows);
        }
        status
    }

    /// Only a fresh, full-length first vote for a different route earns
    /// one early confirmation attempt. Weak onset hints are never votes.
    pub(super) fn early_target(&self) -> Option<&str> {
        let active = self.switches.last().map_or(DEFAULT_LANGUAGE, |s| s.language.as_str());
        self.candidate.as_ref().filter(|e| {
            e.evidence_windows == 1 && e.language != active
                && e.vote_cursor == Some(self.cursor_seconds) && e.first_start_seconds.is_some()
        }).map(|e| e.language.as_str())
    }

    pub(super) fn confirmation_tail(&self) -> Option<&str> {
        self.switches.last().filter(|s| self.align_after_early
            && s.confirmed_at_seconds == self.cursor_seconds).map(|s| s.language.as_str())
    }

    // A full, high-confidence return immediately after an abstention can
    // be rechecked at the next natural pause. Never cross a competing vote.
    pub(super) fn return_floor(&self) -> Option<f64> {
        if self.early_target() != Some(DEFAULT_LANGUAGE) || self.candidate.as_ref()?.confidence < 0.98 {
            return None;
        }
        let last = self.switches.last()?;
        self.unresolved_start.filter(|s| *s >= last.confirmed_at_seconds && *s < self.cursor_seconds)
    }

    pub(super) fn observe_live(&mut self, raw: &Value, available: f64, supported: impl Fn(&str) -> bool) -> Result<(), String> {
        let Some(pair) = raw.get("return_pair") else { return self.observe(raw, available, supported); };
        let invalid = || "Invalid Hinglish return evidence".to_owned();
        let floor = self.return_floor().ok_or_else(invalid)?;
        let votes = pair.as_array().filter(|p| p.len() == 2).ok_or_else(invalid)?;
        let next = raw["next_cursor_seconds"].as_f64().ok_or_else(invalid)?;
        let start = votes[0]["start_seconds"].as_f64().ok_or_else(invalid)?;
        let end = votes[1]["end_seconds"].as_f64().ok_or_else(invalid)?;
        if start < floor || start < self.cursor_seconds - 12.0 || start >= self.cursor_seconds
            || end < self.cursor_seconds - 1.5 || end > next || end - start > 10.001
            || next <= self.cursor_seconds || next > self.cursor_seconds + 6.001 || next > available + 0.001 {
            return Err(invalid());
        }
        // Discard the trigger. Validate and apply both disjoint observations
        // atomically with the same checks as two ordinary detector responses.
        let mut trial = self.clone();
        trial.cursor_seconds = start;
        trial.candidate = None;
        trial.onset_hint = None;
        trial.unresolved_start = None;
        for (i, vote) in votes.iter().enumerate() {
            if !matches!(vote["language"].as_str(), Some("hi" | "en"))
                || vote["state"] != "detected" || vote["voiced_seconds"].as_f64().unwrap_or(0.0) < 2.5 {
                return Err(invalid());
            }
            let mut part = vote.clone();
            part["next_cursor_seconds"] = if i == 0 { vote["end_seconds"].clone() } else { json!(next) };
            trial.observe(&part, available, |_| false)?;
        }
        if trial.switches.len() != self.switches.len() + 1 {
            return Err(invalid());
        }
        trial.align_after_early = next - self.cursor_seconds < 4.0;
        *self = trial;
        Ok(())
    }

    pub(super) fn reject_early_conflict(&mut self) {
        self.align_after_early = false;
        self.unresolved_start = None;
        self.candidate = None;
        self.onset_hint = None;
        self.suggestion = None;
    }

    pub(super) fn observe(&mut self, raw: &Value, available: f64, supported: impl Fn(&str) -> bool) -> Result<(), String> {
        let invalid = || "Invalid background language evidence".to_owned();
        let seconds = |name: &str| raw[name].as_f64().filter(|n| n.is_finite() && *n >= 0.0).ok_or_else(invalid);
        let (start,next) = (seconds("start_seconds")?, seconds("next_cursor_seconds")?);
        if start < self.cursor_seconds || next < start || next > self.cursor_seconds + 12.001 || next > available + 0.001 { return Err(invalid()); }
        let mut observed = None;
        let mut hint = None;
        match raw["state"].as_str() {
            Some("detected") => {
                let end = seconds("end_seconds")?;
                let confidence = seconds("confidence")?;
                let margin = seconds("margin")?;
                let voiced = seconds("voiced_seconds")?;
                let language = raw["language"].as_str().ok_or_else(invalid)?;
                if end <= start || end > next + 0.001 || voiced <= 0.0 || voiced > end - start + 0.05
                    || confidence > 1.0 || margin > 1.0 || margin > confidence || next <= self.cursor_seconds {
                    return Err(invalid());
                }
                let label = match language {
                    "hi" | "en" | DEFAULT_LANGUAGE => DEFAULT_LANGUAGE,
                    value => value,
                };
                let active = self.switches.last().map_or(DEFAULT_LANGUAGE, |s| s.language.as_str());
                // Only the immediately preceding short, speech-dense window
                // can extend a matching onset. It cannot establish a switch.
                if label != active && (label == DEFAULT_LANGUAGE || supported(label))
                    && (0.90..CONFIDENCE).contains(&confidence)
                    && margin >= 0.70 && voiced >= 2.0 && next - self.cursor_seconds <= 6.0
                    && voiced >= 0.8 * (next - self.cursor_seconds)
                {
                    // Include up to two VAD frames of context at the edge,
                    // avoiding a separate model invocation on a tiny sliver.
                    hint = Some((label.to_owned(), if start - self.cursor_seconds <= 0.064 {
                        self.cursor_seconds
                    } else { start }));
                }
                if confidence >= CONFIDENCE && margin >= MARGIN && voiced >= 2.0 {
                    // One contradiction clears a stale hint, never the live route.
                    if self.suggestion.as_ref().is_some_and(|e| e.language != label) {
                        self.suggestion = None;
                    }
                    if label == DEFAULT_LANGUAGE || supported(label) {
                        observed = Some(Evidence {
                            language: label.to_owned(), confidence, margin, voiced_seconds: voiced,
                            evidence_windows: 1, first_start_seconds: Some(start), last_end_seconds: end, vote_cursor: Some(next),
                        });
                    }
                }
            }
            Some("unresolved") => (),
            _ => return Err(invalid()),
        }
        let previous_cursor = self.cursor_seconds;
        if next > previous_cursor {
            // Carry only the immediately preceding undecided window through
            // one potential return. An early abstention consumes no audio.
            if raw["state"] == "unresolved" && raw["reason"] == "low_confidence" {
                self.unresolved_start = Some(previous_cursor);
            } else if !observed.as_ref().is_some_and(|e| e.language == DEFAULT_LANGUAGE)
                || self.candidate.as_ref().is_some_and(|e| e.language == DEFAULT_LANGUAGE) {
                self.unresolved_start = None;
            }
            self.align_after_early = false;
            if let (Some((language, onset)), Some(vote)) = (self.onset_hint.take(), observed.as_mut()) {
                if vote.language == language && start - previous_cursor <= 0.5
                    && onset >= self.switches.last().map_or(0.0, |s| s.confirmed_at_seconds)
                    && onset < previous_cursor && previous_cursor - onset <= 6.0
                {
                    vote.first_start_seconds = Some(onset);
                }
            }
            self.onset_hint = hint;
        }
        self.cursor_seconds = next;
        if self.suggestion.as_ref().is_some_and(|e| next - e.last_end_seconds > MAX_EVIDENCE_AGE) {
            self.suggestion = None;
        }
        let returning = self.switches.last().is_some_and(|s| s.language != DEFAULT_LANGUAGE)
            && self.candidate.as_ref().is_some_and(|e| e.language == DEFAULT_LANGUAGE);
        if returning && !self.candidate.as_ref().and_then(|e| e.vote_cursor)
            .is_some_and(|cursor| next - cursor <= RETURN_VOTE_SECONDS) {
            self.candidate = None;
        }
        let Some(mut evidence) = observed else {
            // An abstention does not count as a vote or advance the vote clock.
            // A conflicting track or even a weak contrary label breaks the pair.
            let neutral_return = returning && (
                (raw["state"] == "unresolved" && raw["reason"] == "low_confidence")
                || (raw["state"] == "detected" && matches!(raw["language"].as_str(), Some("hi" | "en")))
            );
            if next > previous_cursor && raw["reason"] != "insufficient_speech" && !neutral_return {
                self.candidate = None;
            }
            return Ok(());
        };
        if let Some(last) = &self.candidate {
            if last.language == evidence.language && last.first_start_seconds.is_some()
                && evidence.last_end_seconds - last.last_end_seconds <= MAX_EVIDENCE_AGE
            {
                evidence.first_start_seconds = last.first_start_seconds;
                evidence.evidence_windows = last.evidence_windows.saturating_add(1);
                evidence.voiced_seconds += last.voiced_seconds;
                evidence.confidence = evidence.confidence.min(last.confidence);
                evidence.margin = evidence.margin.min(last.margin);
            }
        }
        if evidence.evidence_windows >= 2 {
            self.suggestion = (evidence.language != DEFAULT_LANGUAGE).then(|| evidence.clone());
            let active = self.switches.last().map_or(DEFAULT_LANGUAGE, |s| s.language.as_str());
            if active != evidence.language.as_str() {
                let start_seconds = evidence.first_start_seconds.ok_or_else(invalid)?;
                self.align_after_early = next - previous_cursor < 4.0;
                self.switches.push(LanguageSwitch {
                    language: evidence.language.clone(),
                    start_seconds,
                    confirmed_at_seconds: next,
                });
            }
        }
        self.candidate = Some(evidence);
        Ok(())
    }
}

const FILENAME: &str = "background-language.json";

pub(super) fn load(session: &Path, id: &str) -> Result<Option<Observation>, String> {
    let mut bytes = Vec::new();
    match fs::File::open(session.join(FILENAME)) {
        Ok(file) => file.take((MAX_RECORD_BYTES + 1) as u64).read_to_end(&mut bytes).map_err(|e| e.to_string())?,
        Err(e) if e.kind() == ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(e.to_string()),
    };
    if bytes.len() > MAX_RECORD_BYTES { return Err("Invalid background language record".into()); }
    let record: Value = serde_json::from_slice(&bytes).map_err(|e| e.to_string())?;
    if record["version"] != 1 || record["session_id"] != id { return Err("Invalid background language capture identity".into()); }
    let state: Observation = serde_json::from_value(record["observation"].clone()).map_err(|e| e.to_string())?;
    if !state.cursor_seconds.is_finite() || state.cursor_seconds < 0.0 { return Err("Invalid background language cursor".into()); }
    let mut previous = 0.0;
    for switch in &state.switches {
        if switch.start_seconds < previous || switch.start_seconds >= switch.confirmed_at_seconds
            || switch.confirmed_at_seconds > state.cursor_seconds || switch.language.is_empty()
        {
            return Err("Invalid background language switch".into());
        }
        previous = switch.confirmed_at_seconds;
    }
    if let Some(onset) = state.candidate.as_ref().and_then(|e| e.first_start_seconds) {
        if onset < 0.0 || onset >= state.cursor_seconds {
            return Err("Invalid background language onset".into());
        }
    }
    Ok(Some(state))
}

pub(super) fn save(session: &Path, id: &str, state: &Observation) -> Result<(), String> {
    let mut file = tempfile::NamedTempFile::new_in(session).map_err(|e| e.to_string())?;
    let record = json!({"version":1,"session_id":id,"observation":state});
    let bytes = serde_json::to_vec(&record).map_err(|e| e.to_string())?;
    if bytes.len() > MAX_RECORD_BYTES { return Err("Oversized background language record".into()); }
    file.write_all(&bytes).map_err(|e| e.to_string())?;
    file.as_file().sync_all().map_err(|e| e.to_string())?;
    file.persist(session.join(FILENAME)).map_err(|e| e.to_string())?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    fn probe(start: f64, language: &str) -> Value {
        json!({"state":"detected","language":language,"confidence":0.99,"margin":0.96,"voiced_seconds":4.0,
            "start_seconds":start,"end_seconds":start+4.0,"next_cursor_seconds":start+5.0})
    }
    #[test]
    fn return_replaces_the_trigger_with_two_independent_checks() {
        let mut state = Observation::default();
        for at in [0.0,5.0] { state.observe(&probe(at,"gu"),35.0, |_|true).unwrap(); }
        let gap = json!({"state":"unresolved","reason":"low_confidence",
                         "start_seconds":10.0,"next_cursor_seconds":15.0});
        state.observe(&gap,35.0, |_|true).unwrap();
        state.observe(&probe(15.0,"hi"),35.0, |_|true).unwrap();
        assert_eq!(state.return_floor(),Some(10.0));
        let ok = json!({"next_cursor_seconds":23.0, "return_pair":[probe(10.5,"en"),probe(15.5,"hi")]});
        for key in ["overlap","weak","other","prior","single"] {
            let mut invalid = ok.clone();
            match key {
                "overlap" => invalid["return_pair"][1]["start_seconds"] = json!(14.0),
                "weak" => {
                    invalid["return_pair"][1]["confidence"] = json!(0.94);
                    invalid["return_pair"][1]["margin"] = json!(0.90);
                }
                "other" => invalid["return_pair"][0]["language"] = json!("ur"),
                "prior" => invalid["return_pair"][0]["start_seconds"] = json!(9.9),
                _ => invalid["return_pair"] = json!([probe(10.5,"hi")]),
            }
            assert!(state.observe_live(&invalid,35.0, |_|true).is_err());
            assert_eq!(state.cursor_seconds,20.0);
            assert_eq!(state.switches.len(),1);
        }
        state.observe_live(&ok,35.0, |_|true).unwrap();
        assert_eq!(state.switches.len(),2);
        assert_eq!(state.switches[1].start_seconds,10.5);
        assert_eq!(state.switches[1].confirmed_at_seconds,23.0);
        assert_eq!(state.candidate.as_ref().unwrap().evidence_windows,2);
        assert!(state.observe_live(&ok,35.0, |_|true).is_err());
    }
    #[test]
    fn early_target_requires_fresh_first_vote_and_a_different_route() {
        let mut state = Observation::default();
        assert_eq!(state.early_target(), None);
        state.observe(&probe(0.0, "hi"), 30.0, |_| true).unwrap();
        assert_eq!(state.early_target(), None);
        let mut weak = probe(5.0, "ta");
        weak["confidence"] = json!(0.93);
        weak["margin"] = json!(0.90);
        state.observe(&weak, 30.0, |_| true).unwrap();
        assert_eq!(state.early_target(), None);
        state.observe(&probe(10.0, "ta"), 30.0, |_| true).unwrap();
        assert_eq!(state.early_target(), Some("ta"));
        let retry = json!({"state":"unresolved","reason":"low_confidence",
                           "start_seconds":15.0,"next_cursor_seconds":15.0});
        state.observe(&retry, 30.0, |_| true).unwrap();
        assert!(state.switches.is_empty());
        assert_eq!(state.early_target(), Some("ta"));
        let short = json!({"state":"detected","language":"ta","confidence":0.99,"margin":0.97,
                           "start_seconds":15.0,"end_seconds":18.0,"next_cursor_seconds":18.0,"voiced_seconds":2.8});
        state.observe(&short, 30.0, |_| true).unwrap();
        assert_eq!(state.switches.len(), 1);
        assert_eq!(state.switches[0].start_seconds, 5.0);
        assert_eq!(state.confirmation_tail(), Some("ta"));
        assert_eq!(state.early_target(), None);
        assert!(state.observe(&short, 30.0, |_| true).is_err());
        state.observe(&probe(18.0, "en"), 30.0, |_| true).unwrap();
        assert_eq!(state.early_target(), Some(DEFAULT_LANGUAGE));
        assert_eq!(state.confirmation_tail(), None);
        state.reject_early_conflict();
        assert_eq!(state.early_target(), None);
        state.observe(&probe(23.0, "hi"), 30.0, |_| true).unwrap();
        assert_eq!(state.switches.len(), 1);
    }
    #[test]
    fn retained_return_cannot_schedule_repeated_short_checks() {
        let mut state = Observation::default();
        for (start, language) in [(0.0,"ta"), (5.0,"ta"), (10.0,"hi")] {
            state.observe(&probe(start,language), 30.0, |_| true).unwrap();
        }
        let gap = json!({"state":"unresolved","reason":"low_confidence",
                         "start_seconds":15.0,"next_cursor_seconds":20.0});
        state.observe(&gap, 30.0, |_| true).unwrap();
        assert_eq!(state.early_target(), None);
        state.observe(&probe(20.0, "en"), 30.0, |_| true).unwrap();
        assert_eq!(state.switches.len(), 2);
    }
    #[test]
    fn repeated_audio_never_settles_a_suggestion_and_preferred_languages_clear_it() {
        let mut state = Observation::default();
        state.observe(&probe(0.0,"fr"),30.0, |_|true).unwrap();
        assert!(state.observe(&probe(0.0,"fr"),30.0, |_|true).is_err());
        assert_eq!(state.status("monitoring")["state"],"monitoring");
        state.observe(&probe(5.0,"fr"),30.0, |_|true).unwrap();
        assert_eq!(state.status("monitoring")["language"],"fr");
        state.observe(&probe(10.0,"en"),30.0, |_|true).unwrap();
        let pending = state.status("monitoring");
        assert!(pending["language"].is_null());
        assert_eq!(pending["confirmed_language"], "fr");
        state.observe(&probe(15.0,"hi"),30.0, |_|true).unwrap();
        let back = state.status("monitoring");
        assert_eq!(back["state"], "monitoring");
        assert_eq!(back["confirmed_language"], "hinglish");
        assert_eq!(back["switches"], json!([
            {"language":"fr","start_seconds":0.0,"confirmed_at_seconds":10.0},
            {"language":"hinglish","start_seconds":10.0,"confirmed_at_seconds":20.0},
        ]));
    }
    #[test]
    fn switches_use_speech_onset_across_polls_restarts_and_repeated_votes() {
        let mut state = Observation::default();
        let dir = tempfile::tempdir().unwrap();
        for (start, language) in [(0.0, "hi"), (5.0, "en"), (12.5, "es")] {
            state.observe(&probe(start, language), 60.0, |_| true).unwrap();
        }
        assert_eq!(state.status("monitoring")["switches"], json!([]));
        save(dir.path(), "id", &state).unwrap();
        let mut state = load(dir.path(), "id").unwrap().unwrap();
        for (start, language) in [(18.0, "es"), (23.0, "es"), (28.0, "gu")] {
            state.observe(&probe(start, language), 60.0, |_| true).unwrap();
        }
        let pending = state.status("monitoring");
        assert!(pending["language"].is_null());
        assert_eq!(pending["confirmed_language"], "es");
        assert_eq!(pending["switch_start_seconds"], 12.5);
        assert_eq!(pending["confirmed_at_seconds"], 23.0);
        assert_eq!(pending["cursor_seconds"], 33.0);
        state.observe(&probe(34.0, "gu"), 60.0, |_| true).unwrap();
        state.observe(&probe(39.0, "gu"), 60.0, |_| true).unwrap();
        state.complete = true;
        save(dir.path(), "id", &state).unwrap();
        let result = load(dir.path(), "id").unwrap().unwrap().status("stopped");
        assert_eq!(result["cursor_seconds"], 44.0);
        assert_eq!(result["switches"], json!([
            {"language":"es","start_seconds":12.5,"confirmed_at_seconds":23.0},
            {"language":"gu","start_seconds":28.0,"confirmed_at_seconds":39.0},
        ]));
    }

    #[test]
    fn boundary_hint_follows_the_target_language_across_multiple_models() {
        let mut state = Observation::default();
        for (offset, language) in [(0.0,"gu"), (15.0,"es"), (30.0,"fr"), (45.0,"ta")] {
            let mut hint = probe(offset,language);
            hint["confidence"] = json!(0.93);
            hint["margin"] = json!(0.85);
            let count = state.switches.len();
            state.observe(&hint, 65.0, |_| true).unwrap();
            state.observe(&probe(offset+5.0,language),65.0, |_| true).unwrap();
            assert_eq!(state.switches.len(),count);
            state.observe(&probe(offset+10.0,language),65.0, |_| true).unwrap();
            assert_eq!(state.switches[count].language,language);
            assert_eq!(state.switches[count].start_seconds,offset);
            assert_eq!(state.switches[count].confirmed_at_seconds,offset+15.0);
        }
    }
    #[test]
    fn weak_return_only_moves_the_boundary_after_two_strong_votes() {
        for (language, score, onset) in [("hi",0.9378,10.0),("gu",0.9378,15.0),("hi",0.88,15.0)] {
            let mut state = Observation::default();
            for start in [0.0, 5.0] { state.observe(&probe(start,"ta"), 40.0, |_| true).unwrap(); }
            let mut weak = probe(10.0,language);
            weak["confidence"] = json!(score);
            weak["margin"] = json!(0.8);
            weak["start_seconds"] = json!(10.032);
            state.observe(&weak, 40.0, |_| true).unwrap();
            let mut state: Observation = serde_json::from_value(serde_json::to_value(state).unwrap()).unwrap();
            state.observe(&probe(15.0,"hi"), 40.0, |_| true).unwrap();
            assert_eq!(state.switches.len(),1);
            state.observe(&probe(20.0,"en"), 40.0, |_| true).unwrap();
            assert_eq!(state.switches.len(),2);
            assert_eq!(state.switches[1].start_seconds,onset);
            assert_eq!(state.switches[1].confirmed_at_seconds,25.0);
        }
    }
    #[test]
    fn preferred_return_needs_two_strong_checks_within_thirty_recorded_seconds() {
        for (reason, second, expected) in [
            ("low_confidence", 40.0, 2), ("low_confidence", 40.1, 1),
            ("conflicting_languages", 40.0, 1),
        ] {
            let mut state = Observation::default();
            for (start, language) in [(0.0,"gu"), (5.0,"gu"), (10.0,"hi")] {
                state.observe(&probe(start, language), 60.0, |_| true).unwrap();
            }
            for start in [15.0, 25.0] {
                state.observe(&json!({"state":"unresolved","reason":reason,
                    "start_seconds":start,"next_cursor_seconds":start+10.0}), 60.0, |_| true).unwrap();
            }
            let mut weak = probe(35.0, "en");
            weak["confidence"] = json!(0.91);
            weak["margin"] = json!(0.83);
            state.observe(&weak, 60.0, |_| true).unwrap();
            assert_eq!(state.switches.len(), 1);
            state.observe(&probe(second, "en"), 60.0, |_| true).unwrap();
            assert_eq!(state.switches.len(), expected);
            if expected == 2 { assert_eq!(state.switches[1].start_seconds, 10.0); }
        }
    }
    #[test]
    fn an_abstention_still_breaks_an_outward_switch() {
        let mut state = Observation::default();
        state.observe(&probe(0.0, "gu"), 20.0, |_| true).unwrap();
        state.observe(&json!({"state":"unresolved","reason":"low_confidence",
            "start_seconds":5.0,"next_cursor_seconds":10.0}), 20.0, |_| true).unwrap();
        state.observe(&probe(10.0, "gu"), 20.0, |_| true).unwrap();
        assert!(state.switches.is_empty());
    }
    #[test]
    fn weak_or_conflicting_audio_cannot_confirm_a_gujarati_switch() {
        let mut state = Observation::default();
        let mut weak = probe(0.0, "gu");
        weak["confidence"] = json!(0.9307);
        weak["margin"] = json!(0.8664);
        state.observe(&weak, 50.0, |_| true).unwrap();
        state.observe(&probe(5.0, "gu"), 50.0, |_| true).unwrap();
        state.observe(&json!({"state":"unresolved","reason":"conflicting_languages",
            "start_seconds":10.0,"next_cursor_seconds":15.0}), 50.0, |_| true).unwrap();
        state.observe(&probe(15.0, "gu"), 50.0, |_| true).unwrap();
        state.observe(&probe(20.0, "hi"), 50.0, |_| true).unwrap();
        state.observe(&probe(25.0, "en"), 50.0, |_| true).unwrap();
        assert!(state.switches.is_empty());
        assert!(state.suggestion.is_none());
    }

    #[test]
    fn unsupported_votes_clear_old_hints_without_replacing_the_route() {
        let mut state = Observation::default();
        for (start, language) in [(0.0, "ta"), (5.0, "ta"), (10.0, "xx"), (15.0, "xx")] {
            state.observe(&probe(start, language), 20.0, |code| code == "ta").unwrap();
        }
        assert!(state.suggestion.is_none());
        assert_eq!(state.status("monitoring")["confirmed_language"], "ta");
        assert_eq!(state.switches.len(), 1);
    }

    #[test]
    fn legacy_suggestion_without_an_onset_cannot_trigger_backfill() {
        let mut state: Observation = serde_json::from_value(json!({
            "cursor_seconds":5.0,"complete":false,"suggestion":null,
            "candidate":{"language":"es","confidence":0.99,"margin":0.96,
                "voiced_seconds":4.0,"evidence_windows":1,"last_end_seconds":4.0}
        })).unwrap();
        state.observe(&probe(5.0, "es"), 20.0, |_| true).unwrap();
        assert!(state.switches.is_empty());
        state.observe(&probe(10.0, "es"), 20.0, |_| true).unwrap();
        assert_eq!(state.status("monitoring")["switch_start_seconds"], 5.0);
    }

    #[test]
    fn long_recordings_preserve_every_confirmed_change() {
        let mut state = Observation::default();
        for index in 0..300 {
            let language = if index % 4 < 2 { "es" } else { "hi" };
            state.observe(&probe(index as f64 * 5.0, language), 1500.0, |_| true).unwrap();
        }
        let dir = tempfile::tempdir().unwrap();
        save(dir.path(), "id", &state).unwrap();
        let restored = load(dir.path(), "id").unwrap().unwrap();
        assert_eq!(restored.switches.len(), 150);
        assert_eq!(restored.status("monitoring"), state.status("monitoring"));
    }

    #[test]
    fn a_long_final_backlog_uses_fresh_tail_evidence() {
        let mut state = Observation::default();
        state.observe(&probe(0.0, "fr"), 90.0, |_| true).unwrap();
        state.limit_final_backlog(90.0);
        assert_eq!(state.cursor_seconds, 66.0);
        state.observe(&probe(66.0, "fr"), 90.0, |_| true).unwrap();
        assert!(state.suggestion.is_none());
        state.observe(&probe(71.0, "fr"), 90.0, |_| true).unwrap();
        assert_eq!(state.status("monitoring")["language"], "fr");
    }
    #[test]
    fn unsupported_and_conflicting_windows_cannot_form_a_new_suggestion() {
        let mut state = Observation::default();
        let supports = |code: &str| code == "fr";
        for (offset, language) in [(0.0,"xx"),(5.0,"xx"),(10.0,"fr"),(15.0,"xx"),(20.0,"fr")] {
            state.observe(&probe(offset,language),30.0,supports).unwrap();
        }
        assert!(state.suggestion.is_none());
        let invalid = json!({"state":"unresolved","reason":"insufficient_speech",
            "start_seconds":25.0,"next_cursor_seconds":100.0});
        assert!(state.observe(&invalid,100.0,supports).is_err());
        assert_eq!(state.cursor_seconds,25.0);
    }
    #[test]
    fn uncertain_language_expires_and_completed_session_reloads_its_last_result() {
        let mut state = Observation::default();
        let mut weak = probe(0.0,"de"); weak["confidence"]=json!(0.92); weak["margin"]=json!(0.80);
        state.observe(&weak,100.0, |_|true).unwrap();
        state.observe(&probe(5.0,"de"),100.0, |_|true).unwrap();
        assert_eq!(state.status("monitoring")["state"],"monitoring");
        state.observe(&probe(10.0,"de"),100.0, |_|true).unwrap();
        state.complete=true;
        let dir=tempfile::tempdir().unwrap();
        save(dir.path(),"id",&state).unwrap();
        let record=load(dir.path(),"id").unwrap().unwrap();
        assert_eq!(record.status("monitoring")["state"],"stopped");
        assert_eq!(record.status("monitoring")["language"],"de");
        assert!(load(dir.path(),"other").is_err());
        for start in [15.0,27.0,39.0,51.0,63.0,75.0] {
            state.observe(&json!({"state":"unresolved","reason":"insufficient_speech",
                "start_seconds":start,"next_cursor_seconds":start+12.0}),100.0, |_|true).unwrap();
        }
        assert!(state.suggestion.is_none());
    }
}
