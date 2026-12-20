"""Stage the Apple silicon Trelis preview in a disposable GitHub runner checkout.

Usage: NEXT_PUBLIC_OATS_MAC=1 python3 scripts/trelis_native/stage_preview.py
The edits are confined to this checkout and take place only after all source
anchors have been checked. The helper does not install models or touch user data.
"""
import json
import os
from pathlib import Path
import sys


DATA = "Oats Trelis Preview"
IDENTIFIER = "com.sttapp.trelis-preview"


def replace(source, old, new):
    if source.count(new) == 1 and old not in source:
        return source
    if source.count(old) != 1:
        raise ValueError(f"Expected one source anchor: {old[:90]!r}")
    return source.replace(old, new)


def section(source, start, end, replacement, expected):
    if source.count(replacement) == 1:
        return source
    if source.count(start) != 1:
        raise ValueError(f"Missing or duplicate anchor: {start!r}")
    pos = source.index(start)
    stop = source.index(end, pos + len(start))
    if expected not in source[pos:stop]:
        raise ValueError(f"Unexpected source between {start!r} and {end!r}")
    return source[:pos] + replacement + source[stop:]


def setup_ui(s):
    s = replace(s, "  const [extra, setExtra] = useState(false);\n", "  // This preview installs Trelis only.\n")
    s = section(s, "  const install = async (englishOnly", "    } catch (reason)", """  const install = async () => {
    setBusy(true);
    setError('');
    try {
      await invoke('install_mac_speech', { englishOnly: false, multilingual: false });
      const next = await invoke<Status>('mac_setup_status');
      setStatus(next);
      if (!next.ready) throw new Error('Trelis could not be verified. Please retry setup.');
      window.dispatchEvent(new Event('oats-speech-ready'));
      onReady?.();
""", "install_mac_speech")
    return section(s, '    <h2 className="font-medium">Speech recognition on this Mac', '    <p>Allow microphone', """    <h2 className="font-medium">Trelis on Apple silicon</h2>
    <p>Live transcription for English, Hindi and Hinglish runs locally on your Mac.</p>
    {ready ? <p>Trelis is ready. Choose the language in Recording options.</p> :
      <Button type="button" disabled={!status || running} onClick={() => void install()}>Set up Trelis</Button>}
""", "Download full speech setup")


def setup_rs(s):
    s = section(s, "    let available = |model:", "        error: state.1,", """    let ready = profiles.iter().any(|p| p["id"] == "trelis-auto" && p["available"] == true
        && p["backend"] == "mlx" && p["live_replay_supported"] == true
        && p["available_language_modes"].as_array().is_some_and(|langs|
            ["english", "hindi", "hinglish"].iter().all(|lang| langs.iter().any(|item| item == *lang))));
    Ok(Some(Status {
        running: state.0,
        english_ready: false,
        can_install_english: false,
        ready,
        multilingual: false,
""", "preview_english")
    return section(s, "    if english_only && (multilingual", "    if crate::audio::recording_commands", """    if english_only || multilingual {
        return Err("Only Trelis is supported in this preview.".into());
    }
""", "existing speech installation")


def profiles_rs(s):
    s = section(s, '            "trelis" if cfg!(target_os = "macos")', '            "trelis" => model["backend"]', """            "trelis" if cfg!(target_os = "macos") =>
                cfg!(target_arch = "aarch64") && model["backend"] == "mlx" && model["device"] == "gpu" &&
                model["mlx_schedule"] == "pipeline" && model["mac_live_ready"] == true,
""", "mac_live_ready")
    return section(s, "    fn only_verified_native_mac_configs_offer_live_trelis()", "    #[test]", """    fn only_verified_native_mac_configs_offer_live_trelis() {
        let profile = profile_for("trelis-auto").unwrap();
        let mut config = json!({"models":{"trelis":{"backend":"mlx","device":"gpu","mlx_schedule":"pipeline"}}});
        assert!(!profile.supports_live(&config));
        config["models"]["trelis"]["mac_live_ready"] = true.into();
        assert_eq!(profile.supports_live(&config), cfg!(target_arch = "aarch64"));
        config["models"]["trelis"]["mlx_schedule"] = "serial".into();
        assert!(!profile.supports_live(&config));
    }

""", "mac_live_ready")


def live_runtime(s):
    return replace(s, 'if cfg!(target_os = "macos") && config["models"]["trelis"]["backend"] == "transformers" {',
                   'if cfg!(target_os = "macos") && config["models"]["trelis"]["backend"] == "mlx" {')


def tauri_config(s):
    config = json.loads(s)
    if config.get("identifier") not in (None, IDENTIFIER):
        raise ValueError("Unexpected Mac bundle identifier")
    config["identifier"] = IDENTIFIER
    protocol = config["app"]["security"]["assetProtocol"]
    before = ["$APPDATA/**", "$LOCALDATA/STTApp/recordings/**"]
    after = ["$APPDATA/**", f"$LOCALDATA/{DATA}/recordings/**"]
    if protocol["scope"] not in (before, after):
        raise ValueError("Unexpected Mac recording scope")
    protocol["scope"] = after
    return json.dumps(config, indent=2) + "\n"


def workspace_rs(s):
    s = section(s, "    let explicit = std::env::var_os(\"STTAPP_DATA_DIR\")", "\n}\n\nfn validate_data_root",
                """    let root = dirs::data_local_dir().map(|p| p.join("Oats Trelis Preview"))
        .ok_or("Local application data directory is unavailable")?;
    validate_data_root(root)""", "resolve_data_root")
    return replace(s, 'p.join("STTApp").join("data-location.json")',
                   'p.join("Oats Trelis Preview").join("data-location.json")')


def onboarding(s):
    s = replace(s, "profile.id !== 'trelis-auto' && localActiveProfile(profile.id)",
                "profile.id === 'trelis-auto' && localActiveProfile(profile.id)")
    return section(s, "Record your microphone and computer audio. {englishOnly", "</p>",
                   "Record your microphone and computer audio. Choose English, Hindi or Hinglish in Recording options.",
                   "Choose English")


def dictation_ui(s):
    return section(s, "Start here, speak, then stop and copy", "</p> : (",
                   "Set up Trelis in Transcription. Start here, speak, then stop and copy the result into your app.",
                   "English uses the small call model")


def workflow(s):
    s = section(s, "    const streaming = profiles?.find(item => item.id === 'nemotron-20');",
                "    const runtime = profiles?.find(item => item.id === profile);",
                "    // Trelis serves all three languages in this preview.\n", "streaming: true")
    s = replace(s, "    this.state.profiles = profiles.filter(profile => localActiveProfile(profile.id));",
                "    this.state.profiles = profiles.filter(profile => profile.model === 'trelis' && localActiveProfile(profile.id));")
    s = replace(s, "  const languageMode = localLanguageMode(source.languageMode);",
                "  const languageMode = source.languageMode === 'hindi' || source.languageMode === 'hinglish' ? source.languageMode : 'english';")
    return replace(s, "languageMode, trelisChunkProfile, ...(source.detectLanguage === true ? { detectLanguage: true } : {})",
                   "languageMode, trelisChunkProfile, detectLanguage: false")


def panel(s):
    s = replace(s, "Object.entries(LOCAL_TRANSCRIPTION_LANGUAGES).map(([code, name])",
                "Object.entries(LOCAL_TRANSCRIPTION_LANGUAGES).filter(([code]) => ['english', 'hindi', 'hinglish'].includes(code)).map(([code, name])")
    s = replace(s, '          {!meetingId && <option value="auto" disabled={!autoReady && !autoSelected}>Auto</option>}',
                '          {/* This preview supports explicit Trelis language selection. */}')
    return section(s, '    {!meetingId && !autoReady && <div', '    {!autoSelected && isTrelisProfile',
                   '    {/* No additional language downloads in this preview. */}\n', 'Set up Auto')


def workflow_context(s):
    s = replace(s, "'sttapp.local-workflow.v1'", "'oats.trelis-preview.workflow.v1'")
    return replace(s, "if (!saved && process.env.NEXT_PUBLIC_OATS_LIVE_PREVIEW === '1')", "if (!saved)")


EDITS = {
    "src/lib/local-transcription-workflow.ts": workflow,
    "src/components/LocalTranscriptionPanel.tsx": panel,
    "src-tauri/tauri.macos.conf.json": tauri_config,
    "src-tauri/src/local_workspace.rs": workspace_rs,
    "src-tauri/src/local_transcription.rs": live_runtime,
    "src-tauri/src/local_transcription/profiles.rs": profiles_rs,
    "src-tauri/src/mac_setup.rs": setup_rs,
    "src/components/MacSpeechSetup.tsx": setup_ui,
    "src/components/onboarding/LocalSetup.tsx": onboarding,
    "src/components/DictationSettings.tsx": dictation_ui,
    "src/contexts/LocalWorkflowContext.tsx": workflow_context,
}


def stage(frontend):
    updates = {}
    for rel, transform in EDITS.items():
        path = frontend / rel
        if path.resolve(strict=True) != path or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError(f"Expected an ordinary checkout file at {rel}")
        source = path.read_text(encoding="utf-8")
        try:
            result = transform(source)
            if transform(result) != result:
                raise ValueError("Staging did not stabilize")
        except ValueError as error:
            raise ValueError(f"{rel}: {error}") from error
        if result != source:
            updates[path] = result
    for path, result in updates.items():
        path.write_text(result, encoding="utf-8")
    return len(updates)


def main():
    root = Path(__file__).resolve().parents[2]
    if sys.argv[1:] == ["--self-test"]:
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            copy = Path(temp).resolve()
            for rel in EDITS:
                (copy / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(root / "frontend" / rel, copy / rel)
            count = stage(copy)
            if stage(copy) != 0:
                raise RuntimeError("Repeated staging changed the disposable copy")
            print(f"Checked {len(EDITS)} files, changed {count} in scratch only")
        return
    if (sys.argv[1:] or os.getenv("GITHUB_ACTIONS") != "true" or sys.platform != "darwin"
            or os.getenv("RUNNER_ARCH") != "ARM64"
            or Path(os.environ["GITHUB_WORKSPACE"]).resolve() != root
            or os.getenv("NEXT_PUBLIC_OATS_MAC") != "1"
            or os.getenv("NEXT_PUBLIC_OATS_LIVE_PREVIEW") == "1"):
        raise SystemExit("Run the Trelis preview workflow on Apple silicon, or use --self-test")
    print("Trelis-only preview files staged:", stage(root / "frontend"))


if __name__ == "__main__":
    main()
