"""Mobile-readable review summary and full CSV from the persistent classification history."""
import csv
import json
import os
import time
from pathlib import Path

import classifier
import metrics
import storage

ROOT=Path(__file__).resolve().parent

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
    return " / ".join(fields) or "No relevant metadata parsed; inspect itch page."

def audit_flags(row):
    """Reasons a model decision rests on weak or contradictory evidence; rules and overrides are not flagged."""
    if row["provider"] in ("rules","override") or not row["evidence"]:
        return []
    value=json.loads(row["evidence"])
    flags=[]
    if row["verdict"] and not value.get("gb_extension_detected") and not value.get("rom_feed_or_file"):
        flags.append("Model yes with no .gb or .gbc file and no Game Boy ROM tag; rests on page text alone"
                     +(", and a .gba file is listed" if value.get("gba_extension_detected") else ""))
    if not row["verdict"] and value.get("rom_feed_or_file"):
        flags.append("Model no, but the release carries the Game Boy ROM tag or lists a ROM file")
    return flags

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
    report=["# Classification review","","True means eligible GB/GBC; False means excluded. Both require review. Open each source before labeling. The explanation is the model's claim, not independently verified evidence.",
            "", "Record your review by editing [config/overrides.json](https://github.com/thisjustin816/new-itch-gb-releases/edit/main/config/overrides.json): map the canonical game URL to true or false, **including agreements**. Use {\"verdict\": false, \"note\": \"why\"} to keep a reason. A false on a posted game deletes its Bluesky post on the next run; a true on a rejected or unknown game posts it. The original verdict remains in the audit history.",""]
    report+=[f"Skipped override entry: {md(p)}" for p in problems]
    flagged=[(r,audit_flags(r)) for r in latest.values() if r["release_url"] not in labels]
    flagged=sorted((x for x in flagged if x[1]),key=lambda x:(x[0]["status"]!="posted",-x[0]["id"]))
    report += ["## Needs a look","",f"{len(flagged)} unreviewed model decisions rest on weak or contradictory evidence. Posted releases come first. Open each page, then record the answer in overrides.json.",""]
    if flagged:
        report += ["| Game | Status | Automated | Why flagged |","|---|---|---|---|"]
        report += [f'| [{md(r["title"])}]({r["release_url"]}) | {md(r["status"])} | {verdict(r["verdict"])} | {md("; ".join(f))} |' for r,f in flagged[:30]]
        if len(flagged)>30: report.append("\nRemaining rows are in the CSV artifact, column audit_flags.")
    report.append("")
    report+=corrections_section(db,labels,notes,latest)
    now=int(time.time())
    feeds=metrics.feed_rates(db,labels,now)
    with (out/"feeds.csv").open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.writer(f)
        writer.writerow(["feed","items_90d","decided","yes","hit_rate","labeled","pending"])
        for r in feeds: writer.writerow([r["feed"],r["items"],r["decided"],r["yes"],"" if r["rate"] is None else f'{r["rate"]:.3f}',r["labeled"],r["pending"]])
    report+=["## Feed hit rate, last 90 days","","Share of decided releases that are Game Boy games. Your labels count first, then deleted posts, then the classifier. Archived releases without a label and pending releases are left out. Lowest rate first.","",
             "| Feed | Decided | Yes | Hit rate | Labeled | Pending |","|---|---|---|---|---|---|"]
    report+=[f'| {md(r["feed"].rsplit("/",1)[-1])} | {r["decided"]} | {r["yes"]} | {"n/a" if r["rate"] is None else format(r["rate"],".0%")} | {r["labeled"]} | {r["pending"]} |' for r in feeds]
    tags=metrics.tag_rates(db,labels,now)
    report+=["","## Page tag hit rate, last 90 days","","Tags on at least 3 decided releases. A release counts toward every tag it carries.","","| Tag | Decided | Yes | Hit rate |","|---|---|---|---|"]
    report+=[f'| {md(r["tag"])} | {r["decided"]} | {r["yes"]} | {r["rate"]:.0%} |' for r in tags[:25]]
    prec=metrics.tag_precision(db,labels,classifier.STRICT_TAGS,classifier.TRUSTED_TAGS,now)
    report+=["","## Tag trust, last 90 days","","Precision of classifier yeses you labeled, by page tag, with a 90% Wilson interval. A tag needs 10 labeled yeses before it is proposed. Proposals are advice: tiers change only by editing config/tag_trust.txt.","",
             "| Tag | Tier | Labeled yeses | Correct | Interval | Proposal |","|---|---|---|---|---|---|"]
    report+=[f'| {md(r["tag"])} | {r["tier"]} | {r["labeled"]} | {r["correct"]} | {r["low"]:.0%} to {r["high"]:.0%} | {r["proposal"]} |' for r in prec[:20]]
    if not prec: report.append("| No labeled classifier yeses in the window | | | | | |")
    report.append("")
    for name,group in (("Local model",[r for r in ordered if r["provider"]!="rules"]),("Deterministic rules",[r for r in ordered if r["provider"]=="rules"])):
        reviewed=[r for r in group if r["release_url"] in labels]
        tp=sum(bool(r["verdict"]) and labels[r["release_url"]] for r in reviewed)
        tn=sum(not r["verdict"] and not labels[r["release_url"]] for r in reviewed)
        fp=sum(bool(r["verdict"]) and not labels[r["release_url"]] for r in reviewed)
        fn=sum(not r["verdict"] and labels[r["release_url"]] for r in reviewed)
        accuracy=f"{(tp+tn)/len(reviewed):.1%}" if reviewed else "not measured"
        precision=f"{tp/(tp+fp):.1%}" if tp+fp else "not measured"
        recall=f"{tp/(tp+fn):.1%}" if tp+fn else "not measured"
        report += ["## "+name,"",f"Latest observations: {len(group)}; reviewed: {len(reviewed)}; agreement: {accuracy}; precision: {precision}; recall: {recall}. False positives: {fp}; false negatives: {fn}.","",
                   "| Game | Automated | Explanation | Extracted evidence | Human |","|---|---|---|---|---|"]
        for row in group[:60]:
            label=labels.get(row["release_url"])
            answer="Unreviewed" if label is None else verdict(label)+(" (agrees)" if label==bool(row["verdict"]) else " (differs)")
            report.append(f'| [{md(row["title"])}]({row["release_url"]}) | {verdict(row["verdict"])} | {md(row["reason"])} | {md(evidence_text(row["evidence"]))[:500]} | {answer} |')
        if len(group)>60: report.append("\nRemaining rows and full decision history are in the CSV artifact.")
        report.append("")
    pending=db.execute("SELECT count(*) FROM releases WHERE status='pending'").fetchone()[0]
    report.append(f"Pending releases: {pending}. These are not included in accuracy calculations. Agreement figures apply only to human-labeled games, not the entire population.")
    text="\n".join(report)+"\n"
    (out/"review.md").write_text(text,encoding="utf-8")
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a",encoding="utf-8") as f: f.write(text)
    print("Review generated:",len(rows),"observations,",len(latest),"unique games;",len(labels),"human labels.")

if __name__=="__main__":
    main()
