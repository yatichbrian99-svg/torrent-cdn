"""K5b: tokenizers is installed without the Hub closure it does not use.

`tokenizers==0.23.3` declares `huggingface-hub` in its package metadata. That
requirement exists for `Tokenizer.from_pretrained`, which downloads a tokenizer
from the Hub. This deployment never does that: the verified artifact is a file
on disk, opened by digest and parsed with `Tokenizer.from_str`.

These tests keep the two facts that justify `pip install --no-deps` true:

* no source file in the service imports the Hub or calls a download API;
* importing `tokenizers` does not import `huggingface_hub` (so the package is
  not needed at import time, not just on the code path we happen to use).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]

#: Directories that ship in the image and run with the tokenizer installed.
SOURCE_ROOTS = ("app", "tcdn_ai_sdk", "scripts")

FORBIDDEN = (
    "from_pretrained",
    "huggingface_hub",
    "hf_hub_download",
    "snapshot_download",
)


def _python_files() -> list[Path]:
    files: list[Path] = []
    for root in SOURCE_ROOTS:
        files.extend((BACKEND / root).rglob("*.py"))
    return files


def test_no_source_file_uses_the_hub_or_a_download_api():
    offenders: list[str] = []
    for path in _python_files():
        text = path.read_text(encoding="utf-8", errors="replace")
        for token in FORBIDDEN:
            if token in text:
                offenders.append(f"{path.relative_to(BACKEND)}: {token}")
    assert offenders == [], offenders


def test_importing_tokenizers_does_not_import_huggingface_hub():
    code = (
        "import sys, tokenizers;"
        "print(tokenizers.__version__);"
        "print('hub' if 'huggingface_hub' in sys.modules else 'no-hub')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    lines = result.stdout.split()
    assert lines[0] == "0.23.3"
    assert lines[-1] == "no-hub", result.stdout
