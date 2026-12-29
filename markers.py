"""Decision markers: booleans and short labels that say which parts of a page a decision rested on.

Markers hold no page text. They are stored under "markers" in an observation's evidence JSON.
"""
import json
import re

import classifier
from classifier import DESKTOP, ENGINE, GB, GB_DEV, GBA, MADE_WITH_GB_DEV, MOVED_ON, match

VERSION = 4
SECTION = re.compile(r"(?:^|; )(Title|Distribution|Metadata [a-z ]+|Download|Install|Browser build|Description): ")

def tag_tier(tags):
    """trusted, strict or neutral, using the same tiers as the strict-tag rule."""
    keys = {classifier.tag_key(t) for t in tags.split(",")} - {""}
    if keys & classifier.TRUSTED_TAGS:
        return "trusted"
    return "strict" if keys & classifier.STRICT_TAGS else "neutral"

def made_with_field(value):
    """gb_tool, engine, mixed or None for the page's "Made with" field."""
    tool, engine = bool(match(GB_DEV, value)), bool(match(ENGINE, value))
    return "mixed" if tool and engine else "gb_tool" if tool else "engine" if engine else None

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
            install_mentions_gb=bool(match(GB, " ".join(page.get("install", [])))),
            description_mentions_gb=any(match(GB, b) or match(GB_DEV, b) for b in description),
            description_mentions_gba=any(match(GBA, b) for b in description),
            description_names_engine=any(match(ENGINE, b) for b in description),
            made_with_field=made_with_field(page["meta"].get("made with", "")),
            made_with_phrase=any(match(MADE_WITH_GB_DEV, b) for b in description),
            # A "made with" paragraph that also names another engine or a change of tools; the rule leaves these to the model.
            made_with_phrase_qualified=any(match(MADE_WITH_GB_DEV, b) and (match(ENGINE, b) or match(MOVED_ON, b)) for b in description),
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

def gb_studio_field(value):
    return bool(re.fullmatch(r"GB[\s._-]*Studio",value.strip(),re.I))

def concrete_evidence(page):
    """Signals from downloads, the embedded runtime, and itch's structured metadata."""
    signals={
        "rom":page["gb"],
        "emulator":page.get("verified_emulator") is True,
        "made_with":gb_studio_field(page["meta"].get("made with","")),
    }
    return sorted(key for key,present in signals.items() if present)

NON_GB_CLAIM=re.compile(
    r"\b(?:PC|Windows|macOS|Linux|Android|Playdate|GBA|Game Boy Advance)[ -]+"
    r"(?:only|build|game|version|edition|port)\b"
    r"|\b(?:only\s+(?:runs?|plays?|works?)\s+on|built\s+(?:only\s+)?for)\s+"
    r"(?:a\s+)?(?:PC|Windows|macOS|Linux|Android|Playdate|GBA|Game Boy Advance)\b"
    r"|\b(?:not|never|cannot|can['’]t|won['’]t|doesn['’]t|don['’]t)\s+(?:(?:run|play|work)\s+on|compatible\s+with)\s+"
    r"(?:an?\s+)?(?:(?:real|original|actual)\s+hardware|(?:real\s+)?Game\s*Boy)\b"
    r"|\b(?:is\s+not|isn['’]t)\s+an?\s+Game\s*Boy(?:\s+Colou?r)?\s+game\b",re.I)

def made_with_contradicted(page):
    platforms={p.strip().lower() for p in page["meta"].get("platforms","").split(",") if p.strip()}
    text=[page["title"],*page["install"],*page.get("description_blocks",[page["content"]])]
    return (page["gba"] or bool(platforms and platforms<=DESKTOP)
            or any(match(r"\.(?:exe|msi|apk|dmg|appimage|deb|rpm|pdx)(?![\w.])",name) for name in page["files"])
            or any(NON_GB_CLAIM.search(part) for part in text))

def new_recheck_evidence(current, previous):
    if "concrete_evidence" in previous:
        return set(current)-set(previous["concrete_evidence"])
    # Legacy snapshots did not record every signal. Require affirmative evidence
    # of previous absence and ignore markers made from a later refetch.
    old_markers=previous.get("markers") or {}
    absent=set()
    if previous.get("gb_extension_detected") is False or previous.get("download_listing")==[]:
        absent.add("rom")
    if "metadata" in previous and not gb_studio_field(previous["metadata"].get("made with","")):
        absent.add("made_with")
    if old_markers.get("source")=="decision":
        if "web_emulator" in old_markers and old_markers["web_emulator"] is not True:
            absent.add("emulator")
    return set(current)&absent

def can_reopen(page, provider, reason, new_evidence):
    if new_evidence & {"rom","emulator"}:
        return True
    return ("made_with" in new_evidence and provider=="rules" and reason.startswith("Made with: ")
            and not made_with_contradicted(page))

def unavailable(source, reason):
    """Stands in for markers when a page can no longer be read, so it is not tried again."""
    return dict(version=VERSION, source=source, unavailable=reason)

def attach(evidence, found):
    """The evidence JSON with the markers added, keeping every other field."""
    data = json.loads(evidence) if evidence else {}
    data["markers"] = found
    return json.dumps(data, ensure_ascii=False)
