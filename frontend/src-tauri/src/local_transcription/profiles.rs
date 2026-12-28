use serde_json::{json, Value};
use std::path::Path;

pub(super) struct Profile {
    pub id: &'static str,
    pub model: &'static str,
    pub languages: &'static [&'static str],
}

pub(super) const PROFILES: &[Profile] = &[
    Profile { id: "trelis-20", model: "trelis", languages: &["english", "hindi", "hinglish"] },
    Profile { id: "nemotron-20", model: "nemotron", languages: &["ar", "bg", "cs", "da", "de", "es", "et", "fi", "fr", "hr", "hu", "it", "ja", "ko", "nb", "nl", "pl", "pt", "ro", "ru", "sk", "sv", "tr", "uk", "vi", "zh"] },
    Profile {
        id: "indicconformer-20",
        model: "indicconformer",
        languages: &["as", "bn", "brx", "doi", "gu", "kn", "ks", "kok", "mai", "ml", "mni",
            "mr", "ne", "or", "pa", "sa", "sat", "sd", "ta", "te", "ur"],
    },
];

// The stored language map still selects the same model for saved recordings.
// This additional profile shares the verified multilingual weights and uses
// one persistent stream per track instead of one model per speaker.
const STREAMING: Profile = Profile {
    id: "nemotron-live", model: "nemotron",
    languages: &["english", "hindi", "hinglish",
                 "ar", "bg", "cs", "da", "de", "es", "et", "fi", "fr", "hr", "hu", "it", "ja",
                 "ko", "nb", "nl", "pl", "pt", "ro", "ru", "sk", "sv", "tr", "uk", "vi", "zh"],
};

pub(super) fn profile_for(id: &str) -> Result<&'static Profile, String> {
    if id == STREAMING.id { return Ok(&STREAMING); }
    let canonical = match id { "trelis-auto" | "trelis-5" | "trelis-10" => "trelis-20", _ => id };
    PROFILES.iter().find(|profile| profile.id == canonical)
        .ok_or_else(|| format!("Transcription profile {id} is unavailable for new or resumed jobs"))
}

// The lightweight Mac setup shares the streaming protocol and ships only
// the English files. The worker checks their pinned hashes before decoding.
fn english_preview_installed(config: &Value) -> bool {
    let Some(path) = config["preview_english_path"].as_str().map(Path::new) else { return false; };
    path.is_absolute() && [
        "tokens.txt", "encoder-epoch-99-avg-1.int8.onnx",
        "decoder-epoch-99-avg-1.int8.onnx", "joiner-epoch-99-avg-1.int8.onnx",
    ].iter().all(|name| path.join(name).is_file())
}

impl Profile {
    pub fn validate_language(&self, language: &str) -> Result<(), String> {
        if self.languages.contains(&language)
            || (self.model == "nemotron" && STREAMING.languages.contains(&language)) { Ok(()) }
        else { Err(format!("{} does not support the selected language {language}", self.id)) }
    }

    pub fn python<'a>(&self, config: &'a Value) -> Option<&'a str> {
        config["models"][self.model].get("python_executable")
            .unwrap_or(&config["python_executable"]).as_str()
    }

    pub fn language_available(&self, config: &Value, language: &str) -> bool {
        if self.id == "nemotron-20" && !self.languages.contains(&language) {
            return STREAMING.language_available(config, language);
        }
        // Mirror streaming_request. Full setups keep Hindi and Hinglish on
        // Trelis. Windows also keeps buffered Nemotron and Trelis English.
        // The dedicated previews have no Trelis entry.
        if self.id == STREAMING.id && config["models"]["trelis"].is_object()
            && (cfg!(windows) || matches!(language, "hindi" | "hinglish")) {
            return false;
        }
        let model = &config["models"][self.model];
        let runtime_ready = [self.python(config), config["python_executable"].as_str(), config["worker_script"].as_str(), config["registry_path"].as_str()]
            .into_iter().all(|path| path.is_some_and(|p| Path::new(p).is_absolute() && Path::new(p).is_file()));
        if !runtime_ready || !self.languages.contains(&language) { return false; }
        if self.model == "trelis" {
            return model["artifact_path"].as_str().is_some_and(|p| Path::new(p).exists());
        }
        if model["backend"] != "sherpa_onnx" { return false; }
        let packs = &model["languages"];
        let mut pack = &packs[language];
        if self.id == STREAMING.id {
            if language == "english" && config["preview_english_path"].is_string() {
                return english_preview_installed(config);
            }
            if matches!(language, "english" | "hindi" | "hinglish") {
                // The Japanese and Spanish installation entries both describe
                // the same complete multilingual export, with per-stream prompts.
                pack = packs.get("ja").or_else(|| packs.get("es")).unwrap_or(&Value::Null);
            }
            if pack["source_revision"] != "560ms-int8-2026-06-11" { return false; }
        }
        let Some(root) = pack["artifact_path"].as_str().map(Path::new).filter(|p| p.is_absolute()) else { return false; };
        let Ok(root) = root.canonicalize() else { return false; };
        let keys: &[&str] = if self.model == "nemotron" { &["encoder", "decoder", "joiner", "tokens"] } else { &["model", "tokens"] };
        keys.iter().all(|&key| {
            let digest = pack["sha256"][key].as_str().unwrap_or("");
            digest.len() == 64 && digest.bytes().all(|byte| byte.is_ascii_hexdigit()) &&
                pack["files"][key].as_str().and_then(|file| root.join(file).canonicalize().ok())
                    .is_some_and(|file| file.starts_with(&root) && file.is_file())
        })
    }

    pub fn supports_live(&self, config: &Value) -> bool {
        let model = &config["models"][self.model];
        match self.model {
            "nemotron" => true,
            "trelis" if cfg!(target_os = "macos") && matches!(model["backend"].as_str(), Some("transformers" | "mlx")) =>
                cfg!(target_arch = "aarch64") && model["mac_live_ready"] == true && match model["backend"].as_str() {
                    Some("transformers") => model["device"] == "cpu" && model["dtype"] == "float32",
                    Some("mlx") => model["device"] == "gpu" && model["mlx_schedule"] == "pipeline"
                        && model["mlx_pair"] == true,
                    _ => false,
                },
            "trelis" => model["backend"] == "openvino" && model["device"] == "GPU" &&
                model["export_path"].as_str().is_some_and(|p| Path::new(p).join("conversion-provenance.json").is_file()),
            _ => false,
        }
    }

    pub fn description(&self, config: &Value, id: &str, seconds: u32, supported: bool) -> Value {
        let automatic = id == "trelis-auto";
        let can_preview = self.supports_live(config);
        let installed: Vec<_> = self.languages.iter().copied()
            .filter(|language| supported && (!automatic || can_preview) && self.language_available(config, language)).collect();
        let streaming: Vec<_> = STREAMING.languages.iter().copied()
            .filter(|language| supported && self.id == "nemotron-20" && STREAMING.language_available(config, language))
            .collect();
        let available = !installed.is_empty() || !streaming.is_empty();
        let live = available && can_preview;
        let reason = if !supported { "Install or update the local STT runtime for this window length".to_owned() }
            else if automatic && !can_preview { "Automatic live Trelis requires a compatible local runtime.".to_owned() }
            else if !available { "Install the local runtime and selected language model".to_owned() }
            else if automatic { "Live Trelis uses two 5-second windows, then 10-second windows.".to_owned() }
            else if !streaming.is_empty() { "Live speech uses one shared model with separate microphone and computer audio streams.".to_owned() }
            else if live { format!("Buffered previews use {seconds}-second audio windows plus processing time") }
            else if self.model == "trelis" { "Post-recording transcription is available. Live previews require a compatible local runtime.".to_owned() }
            else { "Transcribes the finalized recording in the selected language".to_owned() };
        json!({"id":id,"model":self.model,"chunk_seconds":seconds,"available":available,
            "reason":reason,"language_modes":self.languages,"available_language_modes":installed,"streaming_language_modes":streaming,
            "preview_english":self.model == "nemotron" && english_preview_installed(config),
            "live_qualified":false,"backend":config["models"][self.model]["backend"],
            "live_replay_supported":live,"recommended_timing":if live {"during-recording"} else {"after-recording"}})
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[cfg(target_os = "macos")]
    #[test]
    fn only_verified_native_mac_configs_offer_live_trelis() {
        let profile = profile_for("trelis-20").unwrap();
        let mut config = json!({"models":{"trelis":{"backend":"transformers","device":"cpu","dtype":"float32"}}});
        assert!(!profile.supports_live(&config));
        config["models"]["trelis"]["mac_live_ready"] = true.into();
        assert_eq!(profile.supports_live(&config), cfg!(target_arch = "aarch64"));
        config["models"]["trelis"]["dtype"] = "float16".into();
        assert!(!profile.supports_live(&config));
        config["models"]["trelis"]["dtype"] = "bfloat16".into();
        config["models"]["trelis"]["device"] = "mps".into();
        assert!(!profile.supports_live(&config));
        config["models"]["trelis"] = json!({"backend":"mlx","device":"gpu","mlx_schedule":"pipeline","mlx_pair":true});
        assert!(!profile.supports_live(&config));
        config["models"]["trelis"]["mac_live_ready"] = true.into();
        assert_eq!(profile.supports_live(&config), cfg!(target_arch = "aarch64"));
        for (key, value) in [("mlx_pair", json!(false)), ("mlx_schedule", json!("serial")), ("device", json!("cpu"))] {
            let mut changed = config.clone();
            changed["models"]["trelis"][key] = value;
            assert!(!profile.supports_live(&changed));
        }
    }

    #[test]
    fn each_manual_language_has_one_profile() {
        let mut languages = std::collections::HashSet::new();
        for profile in PROFILES {
            assert!(profile.validate_language("auto").is_err());
            for language in profile.languages {
                assert!(languages.insert(*language));
                assert!(profile.validate_language(language).is_ok());
            }
        }
        assert_eq!(languages.len(), 50);
        assert!(profile_for("trelis-20").unwrap().validate_language("hindi").is_ok());
        assert!(profile_for("indicconformer-20").unwrap().validate_language("hindi").is_err());
        assert_eq!(profile_for("nemotron-20").unwrap().languages.len(), 26);
        for language in ["ja","es","fr","de","nb","zh"] {
            assert!(profile_for("nemotron-20").unwrap().validate_language(language).is_ok());
        }
        assert!(profile_for("apex-20").is_err());
    }

    #[test]
    fn call_only_setup_advertises_english_without_missing_packs() {
        let temp = tempfile::tempdir().unwrap();
        let file = temp.path().join("runner");
        fs::write(&file, b"fixture").unwrap();
        let config = json!({"python_executable":file,"worker_script":file,"registry_path":file,
            "preview_english_path":temp.path(),
            "models":{"nemotron":{"backend":"sherpa_onnx","languages":{}}}});
        let profile = profile_for("nemotron-20").unwrap();
        assert!(!profile.language_available(&config, "english"));
        for name in ["tokens.txt", "encoder-epoch-99-avg-1.int8.onnx",
            "decoder-epoch-99-avg-1.int8.onnx", "joiner-epoch-99-avg-1.int8.onnx"] {
            fs::write(temp.path().join(name), b"test").unwrap();
        }
        let info = profile.description(&config, "nemotron-20", 20, true);
        assert_eq!(info["streaming_language_modes"], json!(["english"]));
        assert_eq!(info["available_language_modes"], json!([]));
        assert_eq!(info["preview_english"], true);
        assert!(profile.language_available(&config, "english"));
        assert!(!profile.language_available(&config, "hinglish"));
        assert!(!profile.language_available(&config, "ja"));
    }

    #[test]
    fn catalog_requires_files_for_each_language_and_honors_python_override() {
        let root = tempfile::tempdir().unwrap();
        let pack = root.path().join("ja");
        fs::create_dir(&pack).unwrap();
        let python = root.path().join("python");
        fs::write(&python, b"fixture").unwrap();
        let mut config = json!({"python_executable":python,"worker_script":python,"registry_path":python,
            "models":{"nemotron":{"backend":"sherpa_onnx","languages":{"ja":{"artifact_path":pack}}}}});
        let profile = profile_for("nemotron-20").unwrap();
        for key in ["encoder","decoder","joiner","tokens"] {
            fs::write(pack.join(key), b"fixture").unwrap();
            let entry = &mut config["models"]["nemotron"]["languages"]["ja"];
            entry["files"][key] = json!(key);
            entry["sha256"][key] = json!("a".repeat(64));
        }
        let info = profile.description(&config, "nemotron-20", 20, true);
        assert_eq!(info["available_language_modes"], json!(["ja"]));
        let stream = profile_for("nemotron-live").unwrap();
        assert!(!stream.language_available(&config, "english"));
        config["models"]["nemotron"]["languages"]["ja"]["source_revision"] = json!("560ms-int8-2026-06-11");
        for language in ["english", "hindi", "hinglish", "ja"] {
            assert!(stream.language_available(&config, language));
        }
        assert!(!stream.language_available(&config, "ta"));
        assert!(!stream.language_available(&config, "auto"));
        assert!(profile.language_available(&config, "english"));
        let live = profile.description(&config, "nemotron-20", 20, true);
        assert_eq!(live["streaming_language_modes"], json!(["english","hindi","hinglish","ja"]));
        assert_eq!(live["available_language_modes"], json!(["ja"]));
        let mut full = config.clone();
        full["models"]["trelis"] = if cfg!(windows) {
            json!({"backend":"openvino","device":"GPU","artifact_path":pack})
        } else {
            json!({"backend":"mlx","device":"gpu","artifact_path":pack})
        };
        let standard = profile.description(&full, "nemotron-20", 20, true);
        let expected = if cfg!(windows) { json!([]) } else { json!(["english","ja"]) };
        assert_eq!(standard["streaming_language_modes"], expected);
        assert_eq!(standard["available_language_modes"], json!(["ja"]));
        assert_eq!(standard["recommended_timing"], "during-recording");
        for language in ["english", "hindi", "hinglish"] {
            assert_eq!(profile.language_available(&full, language), !cfg!(windows) && language == "english");
            assert!(profile_for("trelis-auto").unwrap().language_available(&full, language));
        }
        assert_eq!(info["live_replay_supported"], true);
        assert_eq!(info["recommended_timing"], "during-recording");
        config["models"]["nemotron"]["python_executable"] = json!(root.path().join("missing"));
        assert!(!profile.language_available(&config, "ja"));
        config["models"]["nemotron"]["python_executable"] = json!(python);
        config["models"]["nemotron"]["languages"]["ja"]["files"]["tokens"] = json!(python);
        assert!(!profile.language_available(&config, "ja"));
        let indic = profile_for("indicconformer-20").unwrap().description(&config, "indicconformer-20", 20, true);
        assert_eq!(indic["recommended_timing"], "after-recording");
    }
}
