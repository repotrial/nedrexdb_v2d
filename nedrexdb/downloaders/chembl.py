import re as _re
from pathlib import Path as _Path
from urllib.request import urlretrieve as _urlretrieve

import requests
import time

from nedrexdb import config as _config
from nedrexdb.common import change_directory as _cd
from nedrexdb.exceptions import (
    ProcessError as _ProcessError,
)
from nedrexdb.logger import logger

version_cache = None

_ATTEMPTS = 6
_TIMEOUT = 60  # seconds, for connecting and for each read


def _url_candidates(url: str) -> list[str]:
    """The URL itself plus its plain-HTTP twin.

    EBI's FTP host intermittently refuses connections on port 443 while serving
    the same files reliably on port 80, so HTTPS URLs get an HTTP fallback.
    """
    if url.startswith("https://"):
        return [url, "http://" + url[len("https://"):]]
    return [url]


def _with_retry(action, url: str, what: str):
    """Run `action(candidate_url)`, alternating between the URL candidates."""
    candidates = _url_candidates(url)
    last_error = None
    for attempt in range(_ATTEMPTS):
        candidate = candidates[attempt % len(candidates)]
        try:
            return action(candidate)
        except Exception as e:
            last_error = e
            logger.warning(f"ChEMBL {what} failed for {candidate} (attempt {attempt + 1}/{_ATTEMPTS}): {e}")
            if attempt < _ATTEMPTS - 1:
                time.sleep(5 * (attempt + 1))
    raise _ProcessError(f"ChEMBL {what} failed after {_ATTEMPTS} attempts: {url} ({last_error})")


def _fetch_text(url: str) -> str:
    response = requests.get(url, timeout=_TIMEOUT)
    response.raise_for_status()
    return response.text


def _download_file(url: str, fname: str) -> None:
    if not url.startswith(("http://", "https://")):
        _urlretrieve(url, fname)  # ftp://
        return
    tmp_fname = f"{fname}.part"
    with requests.get(url, stream=True, timeout=_TIMEOUT) as response:
        response.raise_for_status()
        with open(tmp_fname, "wb") as f:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                f.write(chunk)
    _Path(tmp_fname).replace(fname)


def get_latest_chembl_version() -> str:

    global version_cache
    if not version_cache:
        # correct source urls to match latest version names
        url = _config["sources.chembl.version_url"]
        text = _with_retry(_fetch_text, url, "version lookup")
        pattern = _config["sources.chembl.version_pattern"]
        result = _re.findall(pattern, text)
        if not result:
            raise _ProcessError(f"could not find the latest ChEMBL version at {url}")
        version_cache = str(result[0]).split("_")[1]
    return version_cache


def download_chembl():
    version = get_latest_chembl_version()

    url = _config["sources.chembl.sqlite.url"].format(version)
    logger.info(f"Downloading ChEMBL v{version} from {url}")

    zip_fname = url.rsplit("/", 1)[1]
    chembl_dir = _Path(_config.get("db.root_directory")) / _config.get("sources.directory") / "chembl"
    unichem_url = _config.get("sources.chembl.unichem")["url"]
    unichem_name = unichem_url.rsplit("/", 1)[1]

    chembl_dir.mkdir(exist_ok=True, parents=True)

    with _cd(chembl_dir):
        _with_retry(lambda u: _download_file(u, zip_fname), url, "download")
        _with_retry(lambda u: _download_file(u, unichem_name), unichem_url, "download")
    return version
