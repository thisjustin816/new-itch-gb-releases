"""Decision markers: booleans and short labels that say which parts of a page a decision rested on.

Markers hold no page text. They are stored under "markers" in an observation's evidence JSON.
"""
import json
import re

import classifier
from classifier import DESKTOP, ENGINE, GB, GBA, match

VERSION = 1
SECTION = re.compile(r"(?:^|; )(Title|Distribution|Metadata [a-z ]+|Download|Install|Description): ")

def tag_tier(tags):
    """trusted, strict or neutral, using the same tiers as the strict-tag rule."""
    keys = {classifier.tag_key(t) for t in tags.split(",")} - {""}
    if keys & classifier.TRUSTED_TAGS:
        return "trusted"
    return "strict" if keys & classifier.STRICT_TAGS else "neutral"

def cited_sections(reason):
    """Page sections quoted in a model decision's reason, in a stable order."""
    return sorted(set(SECTION.findall(reason or "")))

def compute(page, source, cited=None):
    """Markers for an extracted page. `source` is "decision" or "refetch"; `cited` lists the sections a model decision cited.

    A page that cannot be read into markers yields an error marker instead of raising, so markers never hold up a decision.
    """
    try:
        description = [e["text"] for e in page["evidence"] if e["section"] == "Description"]
        platforms = {p.strip().lower() for p in page["meta"].get("platforms", "").split(",") if p.strip()}
        files = page["files"]
        out = dict(
            version=VERSION, source=source,
            tag_tier=tag_tier(page["meta"].get("tags", "")),
            subtitle_mentions_gb=bool(match(GB, page.get("subtitle", ""))),
            install_mentions_gb=bool(match(GB, " ".join(page.get("install", [])))),
            description_mentions_gb=any(match(GB, b) for b in description),
            description_mentions_gba=any(match(GBA, b) for b in description),
            description_names_engine=any(match(ENGINE, b) for b in description),
            web_emulator=page.get("web_emulator"),
            apk_only=bool(files) and all(re.search(r"\.apk(?![\w.])", f, re.I) for f in files),
            # The classifier's desktop set, which includes Android.
            desktop_only=bool(platforms) and platforms <= DESKTOP,
        )
    except Exception as e:
        return dict(version=VERSION, source=source, error=type(e).__name__)
    if cited is not None:
        out["cited_sections"] = sorted(set(cited))
    return out

def unavailable(source, reason):
    """Stands in for markers when a page can no longer be read, so it is not tried again."""
    return dict(version=VERSION, source=source, unavailable=reason)

def attach(evidence, found):
    """The evidence JSON with the markers added, keeping every other field."""
    data = json.loads(evidence) if evidence else {}
    data["markers"] = found
    return json.dumps(data, ensure_ascii=False)
