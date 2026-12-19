"""Check the app's unchanged SQL and time incremental imports on an in-memory SQLite database.

Compile the same importer functions and their original regression tests without
an installed desktop, WebView, microphone or any user database.
"""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile

MANIFEST = """
[package]
name = "oats-import-check"
version = "0.0.0"
edition = "2021"
publish = false

[workspace]

[dependencies]
serde_json = "1"
sha2 = "0.10"
chrono = "0.4"
tokio = {version = "1", features = ["macros", "rt", "rt-multi-thread"]}
sqlx = {version = "0.8", default-features = false, features = ["runtime-tokio", "sqlite", "chrono"]}
"""

IMPORTS = """
use std::{collections::{HashMap, HashSet}, path::{Path, PathBuf}, time::Instant};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
"""

MEASURE = """
pub async fn measure(count: usize) -> (Vec<f64>, Vec<(String, String, f64, f64)>) {
    let pool = import_pool().await;
    let mut rows = Vec::new();
    let mut samples = Vec::new();
    let mut revision = 0_u64;
    for target in [count].into_iter().chain((1..=8).map(|n| count + n * 2)) {
        let prior = rows.len();
        for n in prior..target {
            let at = (n / 2) as f64 * (7200.0 / count as f64);
            let track = if n % 2 == 0 { "microphone" } else { "system" };
            rows.push(window("job", track, &n.to_string(), at, at + 1.,
                             &format!("Generated phrase on {track} {n}")));
        }
        revision += 1;
        let mut status = checkpoint("job", revision, rows.clone(), vec![]);
        status["profile"] = json!("nemotron-20");
        status["workflow_role"] = json!("live-final");
        let begin = Instant::now();
        let result = import_status(&pool, "job", "source", true, &status).await.unwrap();
        let ms = begin.elapsed().as_secs_f64() * 1000.;
        assert_eq!(result["imported_count"].as_u64(), Some((target - prior) as u64));
        if prior > 0 { samples.push(ms); }
    }
    let saved = raw_rows(&pool, "source").await;
    assert_eq!(saved.len(), count + 16);
    (samples, saved)
}
"""

COMPARE = """
#[tokio::test]
async fn same_transcript_and_measured_cost_of_new_phrases() {
    for rows in [1440, 2160] {
        let (before, after) = if rows == 1440 {
            (original::measure(rows).await, preview::measure(rows).await)
        } else {
            let b = preview::measure(rows).await;
            (original::measure(rows).await, b)
        };
        assert_eq!(before.1, after.1);
        println!("Import comparison {}", serde_json::json!({
            "rows_before": rows, "rows_after": before.1.len(),
            "baseline_ms": before.0, "preview_ms": after.0
        }));
    }
}
"""


def section(source, start, stop):
    a = source.index(start)
    return source[a:source.index(stop, a)]


def module(root, name):
    worker = (root / "local_transcription.rs").read_text(encoding="utf-8")
    workspace = (root / "local_workspace.rs").read_text(encoding="utf-8")
    valid = section(workspace, "pub fn valid_id(", "\nfn object_dir(")
    key = section(worker, "fn path_key(", "\n#[tauri::command]")
    importer = section(worker, "#[derive(Clone, Debug)]\nstruct CanonicalWindow", "\nfn claude_link(")
    tests = section(worker, "    async fn import_pool()", "    #[test]\n    fn unreadable_checkpoint_is_failed")
    assert 'connect("sqlite::memory:")' in tests
    statements = sorted(line.strip() for line in importer.splitlines() if "sqlx::query" in line)
    contents = "\n".join((IMPORTS, valid, key, importer, tests, MEASURE))
    return "#[cfg(test)] mod " + name + " {\n" + contents + "\n}\n", statements


def main():
    baseline = Path(sys.argv[1]).resolve()
    project = Path(__file__).resolve().parents[1]
    source = Path("frontend/src-tauri/src")
    old, before = module(baseline / source, "original")
    current, after = module(project / source, "preview")
    assert before == after
    print("Identical SQL statements", len(before), flush=True)
    with tempfile.TemporaryDirectory(prefix="oats-import-") as tmp:
        package = Path(tmp)
        (package / "src").mkdir()
        (package / "src/lib.rs").write_text(old + current + COMPARE, encoding="utf-8")
        (package / "Cargo.toml").write_text(MANIFEST, encoding="utf-8")
        for lock in [project / "Cargo.lock", project / "frontend/src-tauri/Cargo.lock"]:
            if lock.is_file():
                shutil.copyfile(lock, package / "Cargo.lock")
                break
        subprocess.run(["cargo", "test", "--release", "--lib", "--", "--test-threads=1", "--nocapture"],
                       cwd=package, env={**os.environ, "CARGO_TARGET_DIR": str(package / "target")}, check=True)


if __name__ == "__main__":
    main()
