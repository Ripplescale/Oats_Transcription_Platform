"""Download just the pinned Oats preview artifact on a new CI runner."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import zipfile


def checksum(path):
    with path.open("rb") as content:
        return hashlib.file_digest(content, "sha256").hexdigest()


def main():
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise SystemExit("Only for a disposable GitHub Actions test")
    source = json.loads(Path(__file__).with_name("downloads.json").read_text())[os.environ["PLATFORM"]]
    repo = os.environ["GITHUB_REPOSITORY"]
    url = f"repos/{repo}/actions/artifacts/{int(source['artifact'])}"
    info = json.loads(subprocess.check_output(["gh", "api", url]))
    assert info["name"] == source["name"] and not info["expired"]
    assert info["workflow_run"]["head_branch"] == "codex/oats-mac-low-memory"
    assert info["workflow_run"]["head_sha"] == source["sha"]
    assert info["workflow_run"]["id"] == source["run"]
    base = Path(os.environ["RUNNER_TEMP"]).resolve() / "oats-recording-test"
    base.mkdir()
    package = base / "download.zip"
    with package.open("xb") as output:
        subprocess.run(["gh", "api", url + "/zip"], check=True, stdout=output)
    digest = checksum(package)
    assert "sha256:" + digest == info["digest"]
    assert digest == source["archive_sha256"]
    with zipfile.ZipFile(package) as content:
        if os.name == "nt":
            assert content.read("SOURCE-COMMIT.txt").decode().strip() == source["sha"]
        content.extractall(base / "verified")
    if os.name != "nt":
        # The pinned archive includes the image and its native checksum file.
        image = base / "verified" / source["filename"]
        actual = checksum(image)
        assert (image.parent / "SHA256SUMS").read_text().strip() == f"{actual}  {image.name}"
        print("Verified Mac image", image.name, actual, flush=True)
    print("Verified recording test package", info["name"], source["sha"], flush=True)


if __name__ == "__main__":
    main()
