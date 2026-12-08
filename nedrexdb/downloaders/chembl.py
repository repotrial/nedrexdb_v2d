import hashlib as _hashlib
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


def _fetch_range(url: str, part: _Path, etag: str | None) -> str | None:
    """Append the rest of `url` to `part`, starting at its current size.

    Returns the ETag seen. Raises on any failure; whatever was received before
    the failure stays in `part` so the next call can continue from there.
    """
    offset = part.stat().st_size if part.exists() else 0
    headers = {}
    if offset:
        headers["Range"] = f"bytes={offset}-"
        if etag:
            headers["If-Range"] = etag  # full file again if it changed on the server
    with requests.get(url, stream=True, timeout=_TIMEOUT, headers=headers) as response:
        if response.status_code == 416:  # nothing left to fetch
            return etag
        response.raise_for_status()
        resumed = response.status_code == 206
        with open(part, "ab" if resumed else "wb") as f:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                f.write(chunk)
        return response.headers.get("ETag") or etag


def _download_file(url: str, fname: str) -> None:
    """Download `url` to `fname`, resuming after dropped connections.

    EBI regularly cuts large transfers after a few MB, so a failed attempt only
    counts against the retry budget when it made no progress at all.
    """
    if not url.startswith(("http://", "https://")):
        _with_retry(lambda u: _urlretrieve(u, fname), url, "download")  # ftp://
        return

    candidates = _url_candidates(url)
    part = _Path(f"{fname}.part")
    part.unlink(missing_ok=True)

    etag = None
    which = 0  # index of the candidate in use; kept while it makes progress
    stalled = 0  # consecutive attempts without any new bytes
    resumes = 0
    while True:
        candidate = candidates[which % len(candidates)]
        before = part.stat().st_size if part.exists() else 0
        try:
            etag = _fetch_range(candidate, part, etag)
            break
        except Exception as e:
            received = part.stat().st_size if part.exists() else 0
            if received > before:
                stalled = 0
                resumes += 1
                if resumes % 25 == 1:
                    logger.info(
                        f"ChEMBL download of {fname} interrupted at {received / 1e6:.0f} MB, resuming "
                        f"(interruption {resumes}): {e}"
                    )
                time.sleep(2)
                continue
            stalled += 1
            which += 1
            logger.warning(f"ChEMBL download failed for {candidate} (attempt {stalled}/{_ATTEMPTS} without progress): {e}")
            if stalled >= _ATTEMPTS:
                raise _ProcessError(f"ChEMBL download failed after {_ATTEMPTS} attempts without progress: {url} ({e})")
            time.sleep(5 * stalled)

    part.replace(fname)
    if resumes:
        logger.info(f"ChEMBL download of {fname} completed after {resumes} interruption(s).")


def _sha256(fname: str) -> str:
    digest = _hashlib.sha256()
    with open(fname, "rb") as f:
        for block in iter(lambda: f.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _verify_checksum(url: str, fname: str) -> None:
    """Compare `fname` with the SHA256 EBI publishes next to it in checksums.txt."""
    name = url.rsplit("/", 1)[1]
    checksums_url = url.rsplit("/", 1)[0] + "/checksums.txt"
    try:
        listing = _with_retry(_fetch_text, checksums_url, "checksum lookup")
    except Exception as e:
        logger.warning(f"Could not fetch {checksums_url}, {name} is not verified: {e}")
        return

    expected = {parts[1]: parts[0] for parts in (line.split() for line in listing.splitlines()) if len(parts) == 2}
    if name not in expected:
        logger.warning(f"{name} is not listed in {checksums_url}, download is not verified.")
        return

    actual = _sha256(fname)
    if actual != expected[name]:
        _Path(fname).unlink()
        raise _ProcessError(f"ChEMBL download {name} is corrupt (sha256 {actual}, expected {expected[name]}); removed it.")
    logger.info(f"ChEMBL download {name} verified (sha256).")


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
        _download_file(url, zip_fname)
        _verify_checksum(url, zip_fname)
        _download_file(unichem_url, unichem_name)
    return version
