"""Fetch all models at image build time.

Only depends on the standard library, huggingface_hub and the pinned
requirements (joblib, scikit-learn), so it can run before the rest of the
code is copied into the image.
"""

import argparse
import hashlib
import json
import logging
import os
import tarfile
import tempfile
import time
import urllib.request
import warnings
from typing import Any, Callable, Dict, List, Tuple, TypeVar

# Plain HTTP downloads time out on stalled connections, so _retry can handle them;
# hf_xet transfers can hang forever. Must be set before huggingface_hub is imported.
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

from huggingface_hub import list_repo_files, snapshot_download  # noqa: E402

MODELS_ARCHIVE_URL = (
    "https://github.com/NyanNyanovich/nyan/releases/download/v0.3/nyan_models.tar.gz"
)
MODELS_ARCHIVE_SHA256 = (
    "1b4f08641f13017cd91e1f859f23a04e0efec200804d812a8c819d61b699fa2a"
)
HF_FILE_EXTENSIONS = (".json", ".txt", ".model")
HF_WEIGHTS_PRIORITY = ("model.safetensors", "pytorch_model.bin")

T = TypeVar("T")


def _retry(name: str, fn: Callable[[], T], retries: int) -> T:
    for attempt in range(1, retries + 1):
        try:
            return fn()
        except Exception as e:
            logging.warning("Fetching %s failed (%d/%d): %s", name, attempt, retries, e)
            if attempt < retries:
                time.sleep(2**attempt)
    raise SystemExit("Could not fetch {} after {} attempts".format(name, retries))


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as r:
        for chunk in iter(lambda: r.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _download_archive(models_dir: str) -> None:
    with tempfile.TemporaryDirectory() as tmp_dir:
        archive_path = os.path.join(tmp_dir, "nyan_models.tar.gz")
        urllib.request.urlretrieve(MODELS_ARCHIVE_URL, archive_path)
        checksum = _sha256(archive_path)
        if checksum != MODELS_ARCHIVE_SHA256:
            raise ValueError("Checksum mismatch: {}".format(checksum))
        with tarfile.open(archive_path) as archive:
            archive.extractall(models_dir, filter="data")


def fetch_release_models(
    config: Dict[str, Any], models_dir: str, retries: int
) -> None:
    paths = [config["lang_detector"], config["cat_detector"]["path"]]
    paths = [os.path.join(models_dir, os.path.basename(p)) for p in paths]
    if all(os.path.exists(p) for p in paths):
        logging.info("Release models already present in %s", models_dir)
        return

    os.makedirs(models_dir, exist_ok=True)
    _retry(MODELS_ARCHIVE_URL, lambda: _download_archive(models_dir), retries)
    missing = [p for p in paths if not os.path.exists(p)]
    if missing:
        raise SystemExit("Models archive does not contain {}".format(missing))


def resave_sklearn_model(path: str) -> None:
    # Release models were pickled with an older scikit-learn; re-saving them with
    # the installed version silences InconsistentVersionWarning at load time
    from joblib import dump, load  # type: ignore

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        model = load(path)
    if not any("Trying to unpickle estimator" in str(w.message) for w in caught):
        return
    dump(model, path)
    logging.info("Re-saved %s with the installed scikit-learn", path)


def _hf_files(repo_id: str, revision: str) -> List[str]:
    top_level = [f for f in list_repo_files(repo_id, revision=revision) if "/" not in f]
    files = [f for f in top_level if f.endswith(HF_FILE_EXTENSIONS)]
    weights = [w for w in HF_WEIGHTS_PRIORITY if w in top_level]
    if not weights:
        raise ValueError("No weights found in {}@{}".format(repo_id, revision))
    return files + weights[:1]


def fetch_hf_models(config: Dict[str, Any], retries: int) -> None:
    repos: List[Tuple[str, str]] = []
    for key in ("embedder", "image_processor"):
        if key in config:
            model_config = config[key]
            repos.append((model_config["model_name"], model_config["revision"]))

    for repo_id, revision in repos:
        name = "{}@{}".format(repo_id, revision)

        def fetch(repo_id: str = repo_id, revision: str = revision) -> None:
            files = _hf_files(repo_id, revision)
            snapshot_download(repo_id, revision=revision, allow_patterns=files)

        _retry(name, fetch, retries)
        logging.info("Fetched %s", name)


def main(annotator_config_path: str, models_dir: str, retries: int) -> None:
    with open(annotator_config_path) as r:
        config: Dict[str, Any] = json.load(r)
    fetch_release_models(config, models_dir, retries)
    cat_detector_path = os.path.basename(config["cat_detector"]["path"])
    resave_sklearn_model(os.path.join(models_dir, cat_detector_path))
    fetch_hf_models(config, retries)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--annotator-config-path", type=str, default="configs/annotator_config.json"
    )
    parser.add_argument("--models-dir", type=str, default="models")
    parser.add_argument("--retries", type=int, default=3)
    args = parser.parse_args()
    main(**vars(args))
