"""Mobile-readable review summary and full CSV from the persistent classification history."""
import csv
import hashlib
import json
import os
import time
from pathlib import Path

import metrics
import storage

ROOT=Path(__file__).resolve().parent
RULE_SAMPLE_PER_VERDICT=2
RULE_SAMPLE_DAYS=30

def md(value):
    s=" ".join(str(value or "").split())
    for a,b in (("&","&amp;"),("<","&lt;"),(">","&gt;"),("|","&#124;"),("[","&#91;"),("]","&#93;"),("!","&#33;"),("*","&#42;"),("_","&#95;"),(chr(96),"&#96;"),("~","&#126;"),("\\","&#92;")):
        s=s.replace(a,b)
    return s

def verdict(value):
    return "True" if value else "False"

def evidence_text(raw):
    if not raw: return "Not captured in initial preview; open itch page."
    value=json.loads(raw)
    metadata=value.get("metadata",{})
    fields=[k+": "+metadata[k] for k in ("made with","platforms","tags","ai disclosure") if metadata.get(k)]
    if value.get("download_listing"):
        fields.append("Downloads: "+"; ".join(value["download_listing"]))
    if value.get("review_required"):
        fields.append("Recheck awaiting approval")
    return " / ".join(fields) or "No relevant metadata parsed; inspect itch page."

RECHECK_REVIEW_FLAG="Suggested yes without new concrete Game Boy evidence. The release remains rejected until approved."

def audit_flags(row):
    """Flag decisions whose stored evidence warrants a human check."""
    if row["provider"]=="override" or not row["evidence"]:
        return []
    value=json.loads(row["evidence"])
    if value.get("review_required"):
        return [RECHECK_REVIEW_FLAG]
    flags=[]
    markers=value.get("markers") or {}
    if row["provider"]=="rules":
        if (row["verdict"] and "download_listing" in value and not value.get("gb_extension_detected")
                and markers.get("web_emulator") is not True
                and not row["reason"].startswith(("Browser build","Installation instructions"))):
            flags.append("Rule yes based on indirect evidence, with no GB/GBC file or verified browser emulator")
        if not row["verdict"] and value.get("rom_feed_or_file"):
            flags.append("Rule no, but the release carries the Game Boy ROM tag or lists a ROM file")
        if not row["verdict"] and value.get("download_listing")==[]:
            flags.append("Rule no on a page with no downloads")
        if not row["verdict"] and row["reason"].startswith(("Jam tag only","Game Boy tag only")):
            flags.append("Rule no based on a tag with no supporting Game Boy evidence")
        return flags
    if row["verdict"] and not value.get("gb_extension_detected") and not value.get("rom_feed_or_file"):
        flags.append("Model yes with no .gb or .gbc file and no Game Boy ROM tag; rests on page text alone"
                     +(", and a .gba file is listed" if value.get("gba_extension_detected") else ""))
    if row["verdict"] and markers and not markers.get("error") and not markers.get("description_mentions_gb") and markers.get("tag_tier")!="trusted":
        flags.append("Model yes, but the description never mentions Game Boy and no trusted Game Boy tag is present")
    if not row["verdict"] and value.get("rom_feed_or_file"):
        flags.append("Model no, but the release carries the Game Boy ROM tag or lists a ROM file")
    return flags

def rule_sample(flagged,now):
    """Give each rule verdict a small sample that rotates each UTC week of recent unreviewed decisions."""
    recent=[(row,flags) for row,flags in flagged
            if row["provider"]=="rules" and row["decided_at"]>=now-RULE_SAMPLE_DAYS*86400]
    week=time.strftime("%G-W%V",time.gmtime(now))
    ranked=sorted(recent,key=lambda item:hashlib.sha256(f'{week}:{item[0]["release_url"]}'.encode()).digest())
    accepted=[item for item in ranked if item[0]["verdict"]]
    rejected=[item for item in ranked if not item[0]["verdict"]]
    return accepted[:RULE_SAMPLE_PER_VERDICT]+rejected[:RULE_SAMPLE_PER_VERDICT]

def audit_table(rows):
    if not rows:
        return []
    return ["| Game | Status | Automated | Why flagged |","|---|---|---|---|"] + [
        f'| [{md(r["title"])}]({r["release_url"]}) | {md(r["status"])} | {verdict(r["verdict"])} | {md("; ".join(f))} |'
        for r,f in rows]+[""]

def corrections_section(db,labels,notes,latest):
    """Every override with its note and what the bot has done about it."""
    rows=["## Corrections","",f"Overrides in config/overrides.json: {len(labels)}.","","| Game | Override | Note | State |","|---|---|---|---|"]
    for url,label in sorted(labels.items()):
        r=db.execute("SELECT title,status FROM releases WHERE url=?",(url,)).fetchone()
        gone=db.execute("SELECT outcome FROM deleted_posts WHERE release_url=?",(url,)).fetchall()
        if r is None: state="Queued, not yet fetched" if label else "Not in the database"
        elif not label and gone: state="Post deleted" if any(g[0]=="deleted" for g in gone) else "Post already gone"
        elif not label and storage.post_uris(db,url): state="Delete pending"
        elif not label: state="Excluded"
        elif r["status"]=="posted": state="Posted"
        else: state="Will post" if r["status"]!="pending" else "Waiting for a decision"
        o=latest.get(url)
        agrees="" if o is None else ", agrees with the classifier" if label==bool(o["verdict"]) else ", differs from the classifier"
        rows.append(f'| [{md(r["title"] if r else url)}]({url}) | {verdict(label)} | {md(notes.get(url,""))} | {state}{agrees} |')
    return rows+[""]

def main():
    db=storage.connect(ROOT/"state/releases.sqlite3")
    labels,notes,problems=storage.load_overrides((ROOT/"config/overrides.json").read_text())
    rows=db.execute("""SELECT o.*,r.title,r.status FROM classification_observations o
      JOIN releases r ON r.url=o.release_url ORDER BY o.id DESC""").fetchall()
    latest={}
    for row in rows: latest.setdefault(row["release_url"],row)
    ordered=sorted(latest.values(),key=lambda r:(r["provider"]=="rules",r["release_url"] in labels,-r["id"]))
    out=ROOT/"review-output"
    out.mkdir(exist_ok=True)
    with (out/"classifications.csv").open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.writer(f)
        writer.writerow(["url","title","provider","automated_verdict","reason","evidence","human_verdict","agreement","status","prompt_hash","content_hash","decided_at","audit_flags"])
        for row in rows:
            label=labels.get(row["release_url"])
            values=[row["release_url"],row["title"],row["provider"],verdict(row["verdict"]),row["reason"],evidence_text(row["evidence"]),
                    "" if label is None else verdict(label),"" if label is None else "yes" if label==bool(row["verdict"]) else "no",
                    row["status"],row["prompt_hash"],row["content_hash"],row["decided_at"],"; ".join(audit_flags(row))]
            writer.writerow(["'"+v if isinstance(v,str) and v.startswith(("=","+","-","@","\t","\r")) else v for v in values])
    report=["# Classification review","","True means eligible GB/GBC; False means excluded. Open the source before changing a decision. The explanation is the model's claim, not independently verified evidence.",
            "", "Record your review by editing [config/overrides.json](https://github.com/thisjustin816/new-itch-gb-releases/edit/main/config/overrides.json): map the canonical game URL to true or false. A recheck can approve a rejected game automatically when it finds new concrete Game Boy evidence. Approve a held suggestion with true after checking the source. A flagged decision you have read and agree with can be recorded with its current answer (true or false) and a note such as \"Reviewed and confirmed\", which removes it from the list. Use {\"verdict\": false, \"note\": \"why\"} to keep a reason. A false on a posted game deletes its Bluesky post on the next run; a true on a rejected or unknown game posts it. The original verdict remains in the audit history.",""]
    report+=[f"Skipped override entry: {md(p)}" for p in problems]
    now=int(time.time())
    flagged=[(r,audit_flags(r)) for r in latest.values() if r["release_url"] not in labels]
    flagged=[item for item in flagged if item[1]]
    held=[(row,[*flags,row["reason"]]) for row,flags in flagged
          if RECHECK_REVIEW_FLAG in flags and row["status"]=="rejected"]
    held.sort(key=lambda item:-item[0]["id"])
    report+=["## Rechecks awaiting approval","",
             f"{len(held)} suggested approvals are still rejected. Review the source before setting an override to true.",""]
    report+=audit_table(held[:30])
    if len(held)>30:
        report+=["Remaining rows are in the CSV artifact, column audit_flags.",""]
    flagged=[item for item in flagged if RECHECK_REVIEW_FLAG not in item[1]]
    model_flags=sorted((item for item in flagged if item[0]["provider"]!="rules"),
                       key=lambda item:(item[0]["status"]!="posted",-item[0]["id"]))
    report += ["## Needs a look","",f"{len(model_flags)} unreviewed model decisions rest on weak or contradictory evidence. Posted releases come first. Open each page, then record the answer in overrides.json.",""]
    report+=audit_table(model_flags[:30])
    if len(model_flags)>30:
        report+=["Remaining rows are in the CSV artifact, column audit_flags.",""]
    sample=rule_sample(flagged,now)
    report += ["## Rule decisions to spot-check","",
               f"{len(sample)} sampled. Shows up to {RULE_SAMPLE_PER_VERDICT} unreviewed yes and no decisions with risk flags from the last {RULE_SAMPLE_DAYS} days.",""]
    report+=audit_table(sample)
    report+=corrections_section(db,labels,notes,latest)
    feeds=metrics.feed_rows(db,labels,now)
    with (out/"feeds.csv").open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.writer(f)
        writer.writerow(["feed","class","decided","yes","proof","corrections"])
        for r in feeds: writer.writerow([r["feed"],r["cls"],r["decided"],r["yes"],r["proof"],r["corrections"]])
    report+=["## Feeds, last 90 days","","Yes share is the share of decided releases that are Game Boy games after your changes, not accuracy: a decision you leave alone counts as correct. Proof share is the share decided by a rule that found a Game Boy file, emulator or hardware. Pending releases and archived releases the classifier has not looked at are left out. Lowest yes share first.",""]
    report+=metrics.feed_table(feeds)+[""]
    for name,group in (("Local model",[r for r in ordered if r["provider"]!="rules"]),("Deterministic rules",[r for r in ordered if r["provider"]=="rules"])):
        changed=sum(r["release_url"] in labels and labels[r["release_url"]]!=bool(r["verdict"]) for r in group)
        report += ["## "+name,"",f"Latest observations: {len(group)}; changed by hand: {changed}.","",
                   "| Game | Automated | Explanation | Extracted evidence | Human |","|---|---|---|---|---|"]
        for row in group[:60]:
            label=labels.get(row["release_url"])
            answer="Unchanged" if label is None else verdict(label)+(" (same)" if label==bool(row["verdict"]) else " (changed)")
            report.append(f'| [{md(row["title"])}]({row["release_url"]}) | {verdict(row["verdict"])} | {md(row["reason"])} | {md(evidence_text(row["evidence"]))[:500]} | {answer} |')
        if len(group)>60: report.append("\nRemaining rows and full decision history are in the CSV artifact.")
        report.append("")
    pending=db.execute("SELECT count(*) FROM releases WHERE status='pending'").fetchone()[0]
    report.append(f"Pending releases: {pending}. They are not counted in any figure above.")
    text="\n".join(report)+"\n"
    (out/"review.md").write_text(text,encoding="utf-8")
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a",encoding="utf-8") as f: f.write(text)
    print("Review generated:",len(rows),"observations,",len(latest),"unique games;",len(labels),"human labels.")

if __name__=="__main__":
    main()
