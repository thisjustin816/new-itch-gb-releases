"""Mobile-readable review summary and full CSV from the persistent classification history."""
import csv
import json
import os
from pathlib import Path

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

def main():
    db=storage.connect(ROOT/"state/releases.sqlite3")
    labels=json.loads((ROOT/"config/overrides.json").read_text())
    labels={storage.canonical(k):v for k,v in labels.items() if type(v) is bool}
    rows=db.execute("""SELECT o.*,r.title,r.status FROM classification_observations o
      JOIN releases r ON r.url=o.release_url ORDER BY o.id DESC""").fetchall()
    latest={}
    for row in rows: latest.setdefault(row["release_url"],row)
    ordered=sorted(latest.values(),key=lambda r:(r["provider"]=="rules",r["release_url"] in labels,-r["id"]))
    out=ROOT/"review-output"
    out.mkdir(exist_ok=True)
    with (out/"classifications.csv").open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.writer(f)
        writer.writerow(["url","title","provider","automated_verdict","reason","evidence","human_verdict","agreement","status","prompt_hash","content_hash","decided_at"])
        for row in rows:
            label=labels.get(row["release_url"])
            values=[row["release_url"],row["title"],row["provider"],verdict(row["verdict"]),row["reason"],evidence_text(row["evidence"]),
                    "" if label is None else verdict(label),"" if label is None else "yes" if label==bool(row["verdict"]) else "no",
                    row["status"],row["prompt_hash"],row["content_hash"],row["decided_at"]]
            writer.writerow(["'"+v if isinstance(v,str) and v.startswith(("=","+","-","@","\t","\r")) else v for v in values])
    report=["# Classification review","","True means eligible GB/GBC; False means excluded. Both require review. Open each source before labeling. The explanation is the model's claim, not independently verified evidence.",
            "", "Record your review by editing [config/overrides.json](https://github.com/thisjustin816/new-itch-gb-releases/edit/main/config/overrides.json): map the canonical game URL to true or false, **including agreements**. This also controls future posting. The original verdict remains in the audit history.",""]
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
