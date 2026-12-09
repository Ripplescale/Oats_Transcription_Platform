//! Prepare the optional AmberNet model before recording. The detector uses the local cache only.
use crate::local_workspace::data_root;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{path::{Path, PathBuf}, time::Duration};
use tokio::{fs, io::{AsyncReadExt, AsyncWriteExt}, sync::Mutex};

const SOURCE: &str = "https://huggingface.co/surogate/ambernet-langid/resolve/3b7b3fbfcc51753745f1d9abd107c9530c391d5b";
static PREPARE: Mutex<()> = Mutex::const_new(());

struct Asset {
    name: &'static str,
    size: u64,
    sha256: &'static str,
}

const MODEL: Asset = Asset {
    name: "ambernet.onnx",
    size: 116_895_058,
    sha256: "67641cf58c92174b40e0bb8988cc1963464d5ec7539c5e11c1a867e91ad35811",
};
const LABELS: Asset = Asset {
    name: "config.json",
    size: 2_534,
    sha256: "2dc3ddbb0eb454c2390f358cb1dc983a0f34e109177cf1b1c5a229826c88788b",
};

fn asset_dir(root: &Path) -> PathBuf {
    root.join("lab").join("models").join("ambernet").join(MODEL.sha256)
}

fn prerequisites(runtime: &Value) -> Result<&str, String> {
    let file = |value: &Value| {
        value.as_str().is_some_and(|path| Path::new(path).is_absolute() && Path::new(path).is_file())
    };
    let python = &runtime["python_executable"];
    if !file(python) || !file(&runtime["speech_gate"]["model_path"]) {
        return Err("Install or repair the local speech runtime before setting up Auto language.".into());
    }
    python.as_str().ok_or_else(|| "Local Python is missing.".into())
}

fn has_expected_size(path: &Path, asset: &Asset) -> bool {
    path.symlink_metadata().is_ok_and(|metadata| metadata.is_file() && metadata.len() == asset.size)
}

pub(crate) fn config(root: &Path, runtime: &Value) -> Result<Value, String> {
    let python = prerequisites(runtime)?;
    let folder = asset_dir(root);
    let model = folder.join(MODEL.name);
    let labels = folder.join(LABELS.name);
    if !has_expected_size(&model, &MODEL) || !has_expected_size(&labels, &LABELS) {
        return Err("Set up Auto language in Recording settings, or choose a language manually.".into());
    }
    Ok(json!({"python_executable": python, "model_path": model, "labels_path": labels}))
}

async fn runtime(root: &Path) -> Result<Value, String> {
    let bytes = fs::read(root.join("runtime.json")).await
        .map_err(|_| "Install the local speech runtime before setting up Auto language.")?;
    serde_json::from_slice(&bytes).map_err(|_| "The local speech runtime configuration could not be read.".into())
}

#[tauri::command]
pub async fn get_local_language_detection_ready() -> bool {
    let Ok(root) = data_root() else { return false; };
    let Ok(runtime) = runtime(&root).await else { return false; };
    if config(&root, &runtime).is_err() {
        return false;
    }
    let directory = asset_dir(&root);
    valid_local(&directory.join(LABELS.name), &LABELS).await
        && valid_local(&directory.join(MODEL.name), &MODEL).await
}

async fn valid_local(path: &Path, asset: &Asset) -> bool {
    if !has_expected_size(path, asset) {
        return false;
    }
    let Ok(mut file) = fs::File::open(path).await else { return false; };
    let mut buffer = vec![0_u8; 64 * 1024];
    let mut digest = Sha256::new();
    let mut count = 0_u64;
    while let Ok(length) = file.read(&mut buffer).await {
        if length == 0 {
            return count == asset.size && format!("{:x}", digest.finalize()) == asset.sha256;
        }
        count += length as u64;
        if count > asset.size {
            return false;
        }
        digest.update(&buffer[..length]);
    }
    false
}

async fn fetch(client: &reqwest::Client, directory: &Path, asset: &Asset) -> Result<(), String> {
    let final_path = directory.join(asset.name);
    if valid_local(&final_path, asset).await {
        return Ok(());
    }
    let temporary = directory.join(format!(".download-{}", uuid::Uuid::new_v4()));
    let result = async {
        let mut response = client.get(format!("{SOURCE}/{}", asset.name)).send().await
            .and_then(reqwest::Response::error_for_status)
            .map_err(|_| "The AmberNet download could not start. Try again.")?;
        if response.content_length().is_some_and(|size| size != asset.size) {
            return Err("The AmberNet download size did not match the expected model.".into());
        }
        let mut file = fs::OpenOptions::new().write(true).create_new(true).open(&temporary).await
            .map_err(|_| "Could not create the local AmberNet download file.")?;
        let mut received = 0_u64;
        let mut digest = Sha256::new();
        while let Some(chunk) = response.chunk().await
            .map_err(|_| "The AmberNet download was interrupted. Try again.")?
        {
            received += chunk.len() as u64;
            if received > asset.size {
                return Err("The AmberNet download exceeded the expected size.".into());
            }
            digest.update(&chunk);
            file.write_all(&chunk).await.map_err(|_| "Could not write the AmberNet model to disk.")?;
        }
        if received != asset.size || format!("{:x}", digest.finalize()) != asset.sha256 {
            return Err("The AmberNet download failed checksum verification. Try again.".into());
        }
        file.sync_all().await.map_err(|_| "Could not save the AmberNet model to disk.")?;
        drop(file);
        fs::rename(&temporary, &final_path).await.map_err(|_| "Could not finish installing the AmberNet model.".into())
    }.await;
    if result.is_err() {
        let _ = fs::remove_file(&temporary).await;
    }
    result
}

#[tauri::command]
pub async fn prepare_local_language_detection() -> Result<(), String> {
    let _guard = PREPARE.lock().await;
    let root = data_root()?;
    prerequisites(&runtime(&root).await?)?;
    let directory = asset_dir(&root);
    fs::create_dir_all(&directory).await.map_err(|_| "Could not create the local AmberNet model folder.")?;
    let client = reqwest::Client::builder()
        .https_only(true)
        .connect_timeout(Duration::from_secs(20))
        .timeout(Duration::from_secs(300))
        .user_agent("oats/ambernet-setup")
        .build()
        .map_err(|_| "Could not initialize the AmberNet download.")?;
    fetch(&client, &directory, &LABELS).await?;
    fetch(&client, &directory, &MODEL).await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn verifies_length_and_hash_for_a_cached_file() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("asset");
        let asset = Asset { name: "asset", size: 3, sha256: "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad" };
        assert!(!valid_local(&path, &asset).await);
        fs::write(&path, b"abcd").await.unwrap();
        assert!(!valid_local(&path, &asset).await);
        fs::write(&path, b"abd").await.unwrap();
        assert!(!valid_local(&path, &asset).await);
        fs::write(&path, b"abc").await.unwrap();
        assert!(valid_local(&path, &asset).await);
    }
}
