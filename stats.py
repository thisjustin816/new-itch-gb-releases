"""Rewrite the statistics block in README.md from the database, at most once a day."""
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import metrics
import storage

ROOT = Path(__file__).resolve().parent
START, END = "<!-- stats:start -->", "<!-- stats:end -->"

def render(db, verdicts, now):
    s = metrics.summary(db, verdicts, now)
    rows = metrics.feed_rows(db, verdicts, now)
    day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
    if not s["decided"]:
        return f"As of {day}, no releases have been classified in the last 90 days."
    lines = [f"As of {day}, over the last 90 days:", "",
             f"- **{s['yes']} Game Boy games** found out of {s['decided']} itch releases checked, {s['posted']} of them posted.",
             f"- **{round(100 * s['ai'] / s['yes'])}% AI-assisted** by the developers' own itch disclosure." if s["yes"] else "- No AI-assisted share yet.",
             f"- Rules decided {round(100 * s['by_rules'] / s['decided'])}% of releases; the local model decided the rest.",
             f"- {s['corrections']} decision{'s' * (s['corrections'] != 1)} changed by hand."]
    best = metrics.top_feed(rows)
    if best:
        lines.append(f"- Most productive feed: `{best['tag']}`, with {best['yes']} games.")
    active=[r for r in rows if r["decided"]]
    idle=[f"`{r['tag']}`" for r in rows if not r["decided"]]
    lines += ["", "Archived games from before the bot started are not counted, since the bot never classified them.", "",
              *metrics.feed_table(active), ""]
    if idle:
        lines += ["No decided games from " + ", ".join(idle) + ".", ""]
    lines += [
              "Yes share is the share of decided releases that are Game Boy games after hand changes, not accuracy. Proof share is the share decided by a rule that found a Game Boy file, emulator or hardware. A share on fewer than 10 releases shows as few."]
    return "\n".join(lines)

def update(readme, block, day):
    """The new README text, or None when the markers are missing or the block already says today."""
    text = readme.read_text(encoding="utf-8")
    if text.count(START) != 1 or text.count(END) != 1 or text.index(START) > text.index(END):
        print("README statistics markers are missing; skipped.", file=sys.stderr)
        return None
    head, rest = text.split(START)
    old, tail = rest.split(END)
    if f"As of {day}," in old:
        return None
    return head + START + "\n" + block + "\n" + END + tail

def main():
    now = int(time.time())
    db = storage.connect(ROOT / "state/releases.sqlite3")
    verdicts, _, _ = storage.load_overrides((ROOT / "config/overrides.json").read_text())
    readme = ROOT / "README.md"
    day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
    new = update(readme, render(db, verdicts, now), day)
    if new is None:
        return
    readme.write_text(new, encoding="utf-8")
    print("README statistics updated for", day)
    if os.getenv("CHECKPOINT_GIT") == "true":
        subprocess.run(["git", "add", "--", "README.md"], check=True)
        if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 1:
            subprocess.run(["git", "commit", "-m", "Refresh README statistics"], check=True)
            subprocess.run(["git", "push", "origin", "HEAD:main"], check=True)

if __name__ == "__main__":
    main()
