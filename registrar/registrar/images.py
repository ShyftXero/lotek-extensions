"""The OS images an operator picks by name, and how a name finds the provider's own image.

Pure: no provider call, no Flask. A provider lists its images under its own ids (a DigitalOcean number, a
Vultr OS id), so a provision request names the OS (``kali``) and the driver looks the image up here.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

# slug -> (label, pattern). The pattern matches from the START of an image name, so a marketplace app
# ("WordPress on Ubuntu 24.04") is not taken for the distribution. Group 1 is the version: newest wins.
OS_IMAGES: dict[str, tuple[str, re.Pattern[str]]] = {
    "ubuntu-lts": ("Ubuntu LTS", re.compile(r"ubuntu\W{0,3}(\d[02468][.-]04)", re.I)),
    "debian": ("Debian", re.compile(r"debian\D{0,12}(\d+)", re.I)),
    # An imported image, so its name is free text: "kali" may stand anywhere in it.
    "kali": ("Kali Linux", re.compile(r".*\bkali\b(?:\D*(\d+(?:\.\d+)?))?", re.I)),
    # Server Core has no desktop to open over RDP.
    "windows-server": ("Windows Server", re.compile(r"(?!.*\bcore\b)windows\D{0,12}(20\d\d)", re.I)),
}


def match_os_image(slug: str, names: Iterable[str]) -> str | None:
    """The newest of ``names`` that is the OS ``slug``, or None when the provider has no such image."""
    pattern = OS_IMAGES[slug][1]
    found = [(m, name) for name in names if (m := pattern.match(name))]
    if not found:
        return None
    return max(found, key=lambda hit: [int(n) for n in re.findall(r"\d+", hit[0].group(1) or "")])[1]


def is_windows(args: dict) -> bool:
    """Whether a ``create_node`` request is for a Windows box.

    ``is_windows`` is for a caller that picked a provider's own image by an id that does not say so.
    """
    return bool(args.get("is_windows")) or "windows" in str(args.get("image") or "").lower()
