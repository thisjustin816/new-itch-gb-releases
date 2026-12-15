"""Paired, read-only comparison on the frozen development manifest."""
import argparse
import hashlib
import json
import os
import statistics
import time
from pathlib import Path
from unittest.mock import patch

import bot
import candidate_classifier as candidate
from local_model import LocalModel

ROOT=Path(__file__).resolve().parent
OUT=ROOT/"holdout-output"
MANIFEST=ROOT/"evaluation/holdout-audited.json"
def write(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2)+"\n")
    tmp.replace(path)
def prepare():
    rows=[]
    manifest=json.loads(MANIFEST.read_text())
    assert len(manifest)==50 and all(r["split"]=="holdout" for r in manifest)
    for c in manifest:
        row=dict(c)
        try:
            status,headers,raw=bot.get(c["url"],5_000_000)
            with patch.object(bot,"get",return_value=(status,headers,raw)):
                base=bot.page_data(c["url"])
            improved=candidate.extract(raw,base)
            row["raw_sha256"]=hashlib.sha256(raw).hexdigest()
            for name,p,rule in (("baseline",base,bot.rules),("candidate",improved,candidate.rule)):
                result=rule(p)
                row[name]=dict(page=p,rule=None if result is None else result[0],rule_reason=None if result is None else result[1])
            print(c["id"],"rules",row["baseline"]["rule"],row["candidate"]["rule"],flush=True)
        except Exception as e:row["fetch_error"]=str(e)[:300];print(c["id"],"fetch error",str(e)[:200],flush=True)
        rows.append(row)
        write(OUT/"inputs.json",rows)
    print("Fetched",sum("fetch_error" not in r for r in rows),"/",len(rows),flush=True)

def run(variant,shard,shards):
    rows=json.loads((OUT/"inputs.json").read_text())
    model=Candidate if variant=="candidate" else LocalModel
    m=model()
    out=[]
    dest=OUT/f"result-{variant}-{shard}.json"
    jobs=[r for i,r in enumerate(rows) if i%shards==shard and "fetch_error" not in r and r[variant]["rule"] is None]
    try:
        if jobs:m.ensure()
        for row in jobs:
            rec={"id":row["id"],"raw_sha256":row["raw_sha256"]}
            start=time.monotonic()
            try:
                verdict,reason=m.classify(row[variant]["page"])
                rec.update(prediction=verdict,reason=reason,metrics=m.last_metrics)
                if variant=="candidate":rec["evidence"]=m.last_evidence
            except Exception as e:rec["error"]=str(e)[:400]
            rec["seconds"]=round(time.monotonic()-start,2)
            out.append(rec)
            write(dest,out)
            print(row["id"],"expected",row["expected"],"got",rec.get("prediction"),"seconds",rec["seconds"],flush=True)
    finally:
        m.close()
        write(dest,out)
Candidate=candidate.Candidate

def stats(rows,key):
    valid=[r for r in rows if type(r.get(key)) is bool]
    tp=sum(r["expected"] and r[key] for r in valid)
    tn=sum(not r["expected"] and not r[key] for r in valid)
    fp=sum(not r["expected"] and r[key] for r in valid)
    fn=sum(r["expected"] and not r[key] for r in valid)
    def pct(n,d):return round(100*n/d,2) if d else None
    return dict(n=len(rows),valid=len(valid),accuracy=pct(tp+tn,len(valid)),precision=pct(tp,tp+fp),recall=pct(tp,tp+fn),fp=fp,fn=fn,errors=len(rows)-len(valid))

def score():
    rows=json.loads((OUT/"inputs.json").read_text())
    for variant in ("baseline","candidate"):
        results={}
        for p in OUT.rglob(f"result-{variant}-*.json"):
            for r in json.loads(p.read_text()):
                if r["id"] in results:raise RuntimeError("Duplicate result")
                results[r["id"]]=r
        for r in rows:
            if "fetch_error" in r:continue
            info=r[variant]
            result=results.get(r["id"],{})
            if result and result["raw_sha256"]!=r["raw_sha256"]:raise RuntimeError("Snapshot mismatch")
            r[variant+"_prediction"]=info["rule"] if type(info["rule"]) is bool else result.get("prediction")
            r[variant+"_result"]=result
    groups={"all_provisional_included":rows,"reviewed_baseline_ambiguous":[r for r in rows if r.get("label_status") in ("source-reviewed-2026-12-15","user-reviewed-2026-12-15") and "fetch_error" not in r and r["baseline"]["rule"] is None],
            "reviewed_paired":[r for r in rows if r.get("label_status") in ("source-reviewed-2026-12-15","user-reviewed-2026-12-15") and type(r.get("baseline_prediction")) is bool and type(r.get("candidate_prediction")) is bool],
            "source_reviewed":[r for r in rows if r.get("label_status") in ("source-reviewed-2026-12-15","user-reviewed-2026-12-15")]}
    report=["# Frozen candidate: independent holdout","","Same raw HTML for baseline and candidate. 50 reserved cases, 44 creator-page reviewed and six confirmed by the user. Three reference verdicts corrected before inference. Use source_reviewed and reviewed_paired as primary metrics; no tuning on holdout.","","| Group | Variant | Coverage | Accuracy | Precision | Recall | FP | FN |","|---|---|---:|---:|---:|---:|---:|---:|"]
    metrics={}
    for group,items in groups.items():
        metrics[group]={}
        for v in ("baseline","candidate"):
            s=stats(items,v+"_prediction")
            metrics[group][v]=s
            report.append(f'| {group} | {v} | {s["valid"]}/{s["n"]} | {s["accuracy"]}% | {s["precision"]}% | {s["recall"]}% | {s["fp"]} | {s["fn"]} |')
    report+=["","## AI usage and runtime",""]
    for v in ("baseline","candidate"):
        items=[r[v+"_result"] for r in rows if r.get(v+"_result")]
        times=[r["seconds"] for r in items if type(r.get("prediction")) is bool]
        report.append(f'- {v}: {len(items)} AI attempts, {len(times)} successes; median {statistics.median(times) if times else None} s.')
    report+=["","## Disagreements and failures",""]
    for r in rows:
        a,b=r.get("baseline_prediction"),r.get("candidate_prediction")
        if a!=r["expected"] or b!=r["expected"] or a!=b:
            report.append(f'- [{r["id"]}]({r["url"]}) expected {r["expected"]}; baseline {a}; candidate {b}; label {r.get("label_status")}.')
    # Drop source bodies from long-lived comparison; evidence cited in candidate results retained.
    for r in rows:
        for v in ("baseline","candidate"):
            if v in r:r[v].pop("page",None)
    write(OUT/"comparison.json",rows)
    write(OUT/"metrics.json",metrics)
    summary="\n".join(report)+"\n"
    (OUT/"report.md").write_text(summary)
    print(summary,flush=True)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as f:f.write(summary)
if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("phase",choices=("prepare","run","score"))
    p.add_argument("--variant",choices=("baseline","candidate"),default="candidate")
    p.add_argument("--shard",type=int,default=0)
    p.add_argument("--shards",type=int,default=10)
    a=p.parse_args()
    if a.phase=="prepare":prepare()
    elif a.phase=="run":run(a.variant,a.shard,a.shards)
    else:score()
