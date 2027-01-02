"""
Default classes

Taken from default classes in aw-webui
"""

import json
import logging
import random
from typing import (
    Any,
    Dict,
    List,
    Optional,
    Tuple,
)

import aw_client

logger = logging.getLogger(__name__)

CategoryId = List[str]
CategorySpec = Dict[str, Any]

# The rules of `defaultCategories` in aw-webui (src/util/classes.ts), in the same
# order. Change them there first, then here: with other rules, a computer whose
# categories were never edited gets other hours here than on the Activity page.
# Categories without a rule (Media, Comms) are left out, they never match an event.
default_classes: List[Tuple[CategoryId, CategorySpec]] = [
    (
        ["Work"],
        {
            "type": "regex",
            "regex": r"Google Docs|Google Sheets|libreoffice|ReText|TextEdit|^Pages$|Obsidian|Microsoft Word|WINWORD|Microsoft Excel|EXCEL\.EXE|PowerPoint|POWERPNT|Adobe Acrobat|^Acrobat( Reader|\.exe)?$|AcroRd|Zotero|^Notion(\.exe)?$",
        },
    ),
    (
        ["Work", "Programming"],
        {
            "type": "regex",
            "regex": r"GitHub|Stack Overflow|BitBucket|Gitlab|vim(rc|diff|tutor)?\b|Spyder|^kate$|Ghidra|Scite|iTerm|Visual Studio Code|^(Windows)?Terminal(\.exe)?$|^kitty$|Alacritty|alacritty|WezTerm|wezterm|JetBrains|jetbrains|PyCharm|pycharm|IntelliJ|^idea(64)?\.exe$|WebStorm|webstorm|DBeaver|dbeaver|^[Pp]ostman(\.exe)?$",
        },
    ),
    (
        ["Work", "Programming", "ActivityWatch"],
        {"type": "regex", "regex": r"ActivityWatch|\baw-", "ignore_case": True},
    ),
    (
        ["Work", "Image"],
        {
            "type": "regex",
            "regex": r"GIMP|Inkscape|^Figma(\.exe)?$|– Figma|^(Adobe )?(Photoshop|Illustrator)( \d+|\.exe)?$",
        },
    ),
    (["Work", "Video"], {"type": "regex", "regex": "Kdenlive"}),
    (["Work", "Audio"], {"type": "regex", "regex": "Audacity"}),
    (["Work", "3D"], {"type": "regex", "regex": "Blender"}),
    (["Media", "Games"], {"type": "regex", "regex": "Minecraft|RimWorld"}),
    (["Media", "Video"], {"type": "regex", "regex": "YouTube|Plex|VLC|Netflix"}),
    (
        ["Media", "Social Media"],
        {
            "type": "regex",
            "regex": "reddit|Facebook|Twitter|Instagram|devRant|LinkedIn|Hacker News",
            "ignore_case": True,
        },
    ),
    (
        ["Media", "Music"],
        {"type": "regex", "regex": "Spotify|Deezer|Amazon Music", "ignore_case": True},
    ),
    (
        ["Comms", "IM"],
        {
            "type": "regex",
            "regex": r"Messenger|Telegram|Signal|WhatsApp|Rambox|Slack|Riot|Element|Discord|Nheko|NeoChat|Mattermost|^Texts$|^(Zoom|zoom\.us|Zoom\.exe|zoom)$|Zoom Workplace|Microsoft Teams",
        },
    ),
    (
        ["Comms", "Email"],
        {"type": "regex", "regex": "Gmail|Thunderbird|mutt|alpine|Superhuman"},
    ),
]


def get_classes(
    awc: Optional[aw_client.ActivityWatchClient] = None,
) -> List[Tuple[List[str], dict]]:
    """
    Get classes from server-side settings using the supplied client, or a new default client.
    Missing, invalid or unavailable settings fall back to the default classes.
    An explicitly saved empty list means "no categories" and returns [],
    matching aw-webui and aw-server-rust.
    """
    if awc is None:
        awc = aw_client.ActivityWatchClient(f"get-setting-{random.randint(0, 10000)}")
    try:
        classes = awc.get_setting("classes")
    except Exception:
        logger.warning(
            "Failed to get classes from server, using default classes as fallback"
        )
        return default_classes
    if isinstance(classes, str):
        # Some writers double-encode the setting as a JSON string.
        try:
            classes = json.loads(classes)
        except ValueError:
            classes = None
    if not isinstance(classes, list) or not all(
        isinstance(v, dict)
        and isinstance(v.get("name"), list)
        and all(isinstance(part, str) for part in v["name"])
        and isinstance(v.get("rule"), dict)
        for v in classes
    ):
        logger.warning(
            "Classes setting is unset or invalid, using default classes as fallback"
        )
        return default_classes
    # map into list of tuples
    return [(v["name"], v["rule"]) for v in classes]
