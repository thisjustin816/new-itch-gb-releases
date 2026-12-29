"""Decision markers: booleans and short labels that say which parts of a page a decision rested on.

Markers hold no page text. They are stored under "markers" in an observation's evidence JSON.
"""
import json
import re

import classifier
from classifier import DESKTOP, ENGINE, GB, GB_DEV, GBA, MADE_WITH_GB_DEV, MOVED_ON, match

VERSION = 4
SECTION = re.compile(r"(?:^|; )(Title|Distribution|Metadata [a-z ]+|Download|Install|Description): ")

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

# Rule evidence eligible to reopen an earlier rejection. Generic tags and
# description mentions are deliberately absent from this list.
RECHECK_RULE_EVIDENCE = {
    "Installation instructions name a GB/GBC emulator": "install_emulator",
    "Installation instructions specify GB/GBC hardware or emulator": "install_hardware",
    "Description says it was made with a Game Boy development tool": "description_tool",
    "Description says it runs on GB/GBC hardware or emulators": "description_hardware",
}

def concrete_evidence(page, found):
    install=" ".join(page["install"])
    description=[e["text"] for e in page["evidence"] if e["section"]=="Description"]
    signals={
        "rom": page["gb"],
        "emulator": page.get("web_emulator") is True,
        "made_with": found.get("made_with_field")=="gb_tool",
        "install_emulator": match(classifier.GB_EMU,install),
        "install_hardware": match(GB,install) and match(classifier.INSTALL_COMPATIBILITY,install),
        "description_tool": any(match(MADE_WITH_GB_DEV,b) and not match(ENGINE,b)
                                and not match(MOVED_ON,b) for b in description),
        "description_hardware": any(match(GB,b) and match(classifier.HARDWARE,b)
                                    and not match(GBA,b) for b in description),
    }
    return sorted(key for key,present in signals.items() if present)

def new_recheck_evidence(current, previous):
    if "concrete_evidence" in previous:
        return set(current)-set(previous["concrete_evidence"])
    # Legacy snapshots did not record every signal. Require affirmative evidence
    # of previous absence and ignore markers made from a later refetch.
    old_markers=previous.get("markers") or {}
    absent=set()
    if previous.get("gb_extension_detected") is False or previous.get("download_listing")==[]:
        absent.add("rom")
    if "metadata" in previous and not match(GB_DEV,previous["metadata"].get("made with","")):
        absent.add("made_with")
    if old_markers.get("source")=="decision":
        if "web_emulator" in old_markers and old_markers["web_emulator"] is not True:
            absent.add("emulator")
        if old_markers.get("made_with_phrase") is False:
            absent.add("description_tool")
        if old_markers.get("description_mentions_gb") is False:
            absent.add("description_hardware")
    return set(current)&absent

def can_reopen(provider, reason, new_evidence):
    if new_evidence & {"rom","emulator"}:
        return True
    if provider=="rules":
        signal="made_with" if reason.startswith("Made with: ") else RECHECK_RULE_EVIDENCE.get(reason)
        return signal in new_evidence
    return False

def unavailable(source, reason):
    """Stands in for markers when a page can no longer be read, so it is not tried again."""
    return dict(version=VERSION, source=source, unavailable=reason)

def attach(evidence, found):
    """The evidence JSON with the markers added, keeping every other field."""
    data = json.loads(evidence) if evidence else {}
    data["markers"] = found
    return json.dumps(data, ensure_ascii=False)
