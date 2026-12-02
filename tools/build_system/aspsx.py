import hashlib
import io
import logging
import os
import platform
import tarfile
import urllib.request
from pathlib import Path

from .env import Environment

LOG = logging.getLogger(__name__)

ASPSX_VERSION = "v1.0.0"
ASPSX_URL = "https://github.com/sozud/aspsx-c/releases/download"
ASPSX_ASSET = f"aspsx-{ASPSX_VERSION}-linux-x86_64.tar.gz"
ASPSX_SHA256 = "2b541a1d8777781340e22930556dc28b6f7803de392ffd55c13c261a14b71f0a"


def get_aspsx(env: Environment) -> Path:
    override = os.environ.get("ASPSX_C")
    if override:
        return Path(override).resolve()

    if not env.files.aspsx.is_file():
        fetch_aspsx(env.files.aspsx)
    return env.files.aspsx


def fetch_aspsx(output: Path):
    if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        raise RuntimeError(
            "No `aspsx` release binary for this platform; set `ASPSX_C` to a local build"
        )

    url = f"{ASPSX_URL}/{ASPSX_VERSION}/{ASPSX_ASSET}"
    LOG.info("Downloading `aspsx`: %s", url)
    with urllib.request.urlopen(url) as response:
        data = response.read()

    sha256 = hashlib.sha256(data).hexdigest()
    if sha256 != ASPSX_SHA256:
        raise RuntimeError(
            f"SHA-256 mismatch for {ASPSX_ASSET}: expected {ASPSX_SHA256}, got {sha256}"
        )

    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        binary = tar.extractfile("./aspsx")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(binary.read())
    output.chmod(0o755)
