"""Offline scoring and reproducible model benchmark; never opens production SQLite."""
import argparse
import csv
import hashlib
import json
import os
import re
import statistics
import threading
import time
from pathlib import Path

ROOT=Path(__file__).resolve().parent
DATA=ROOT/"expanded-output/development.json"
OUT=ROOT/"expanded-output"

def write(path,obj):
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    tmp.replace(path)

def cases():
    rows=json.loads(DATA.read_text())
    assert len(rows)==150 and len({r["id"] for r in rows})==150 and len({r["url"] for r in rows})==150
    assert sum(r["expected"] for r in rows)==75
    assert all(r.get("split")=="development" for r in rows)
    return rows

def prepare():
    import bot
    rows=[]
    for case in cases():
        row=dict(case)
        try:
            page=bot.page_data(case["url"])
            page["content"]=page["content"][:14000]
            result=bot.rules(page)
            row.update(page=page,rules=None if result is None else result[0],
                       rules_reason=None if result is None else result[1],
                       input_sha256=hashlib.sha256(page["content"].encode()).hexdigest())
            print(case["id"],"rules",row["rules"],flush=True)
        except Exception as e:
            row["fetch_error"]=str(e)[:500]
            print(case["id"],"fetch failed",row["fetch_error"],flush=True)
        rows.append(row)
        write(OUT/"inputs.json",rows)
    # Read-only feed redirect regression check; no DB or state writes.
    feeds=[]
    for url in (ROOT/"config/feeds.txt").read_text().splitlines():
        if not url.strip(): continue
        try:
            status,_,body=bot.get(url,8_000_000)
            feeds.append(dict(url=url,status=status,entries=len(list(bot.rss_items(body)))))
        except Exception as e:
            feeds.append(dict(url=url,error=str(e)[:300]))
    write(OUT/"feed-check.json",feeds)
    print("Feed validation:",sum("error" not in f for f in feeds),"/",len(feeds),flush=True)

class Memory:
    """Approximate peak sum of Ollama server and child process RSS, sampled every 0.25s."""
    def __init__(self,pid):
        self.pid=pid
        self.peak_kib=0
        self.stop=threading.Event()
        self.thread=threading.Thread(target=self.sample,daemon=True)
    def sample(self):
        while not self.stop.is_set():
            try:
                stack=[self.pid]
                seen=set()
                rss=0
                while stack:
                    pid=stack.pop()
                    if pid in seen: continue
                    seen.add(pid)
                    try:
                        root=Path("/proc")/str(pid)
                        status=(root/"status").read_text()
                        match=re.search(r"^VmRSS:\s+(\d+)",status,re.M)
                        if match: rss+=int(match[1])
                        for task in (root/"task").iterdir():
                            try: stack.extend(int(x) for x in (task/"children").read_text().split())
                            except (OSError,ValueError): pass
                    except (OSError,ValueError): pass
                self.peak_kib=max(self.peak_kib,rss)
            except OSError: pass
            self.stop.wait(.25)
    def __enter__(self):
        self.thread.start()
        return self
    def __exit__(self,*args):
        self.stop.set()
        self.thread.join()

def flags(reason,page):
    # Narrow heuristic: flags unsupported native extensions specifically claimed
    # to be in a download listing. Not a complete hallucination detector.
    result=[]
    if re.search(r"download|file listing|listed file|available file",reason,re.I):
        for ext in (".gb",".gbc",".gba"):
            if re.search(re.escape(ext)+r"(?![a-z0-9])",reason,re.I) and not re.search(re.escape(ext)+r"(?![a-z0-9])"," ".join(page["files"]),re.I):
                result.append("Review download-extension claim: "+ext)
    return result

def run(shard,shards):
    from local_model import LocalModel
    source=json.loads((OUT/"inputs.json").read_text())
    model=LocalModel()
    dest=OUT/("results-"+os.environ["BENCHMARK_ID"]+"-"+str(shard)+".json")
    rows=[]
    meta=dict(model=os.environ["BENCHMARK_ID"],tag=model.model,shard=shard,shards=shards,
              prompt_sha256=hashlib.sha256((ROOT/"config/prompt.md").read_bytes()).hexdigest())
    setup_start=time.monotonic()
    try:
        model.ensure()
        meta.update(model_identity=model.identity,setup_seconds=round(time.monotonic()-setup_start,2))
        first=True
        for index,case in enumerate(source):
            if index%shards!=shard: continue
            # Benchmark only the pages requiring the model in the production pipeline.
            # Definitive rules are separately scored for all 150 pages.
            if type(case.get("rules")) is bool: continue
            result={k:v for k,v in case.items() if k!="page"}
            if "fetch_error" in case:
                rows.append(result)
                write(dest,dict(meta=meta,rows=rows))
                continue
            result["cold_first_request"]=first
            first=False
            start=time.monotonic()
            with Memory(model.proc.pid) as memory:
                try:
                    verdict,reason=model.classify(case["page"])
                    result.update(prediction=verdict,reason=reason,metrics=getattr(model,"last_metrics",{}),
                                  evidence_flags=flags(reason,case["page"]))
                except Exception as e:
                    result["inference_error"]=str(e)[:500]
            result["wall_seconds"]=round(time.monotonic()-start,2)
            result["peak_process_tree_rss_mib"]=round(memory.peak_kib/1024,1)
            rows.append(result)
            write(dest,dict(meta=meta,rows=rows))
            print(case["id"],"expected",case["expected"],"got",result.get("prediction"),"seconds",result["wall_seconds"],flush=True)
    finally:
        model.close()
        write(dest,dict(meta=meta,rows=rows))

def stats(rows,pred):
    valid=[r for r in rows if type(pred(r)) is bool]
    tp=sum(r["expected"] and pred(r) for r in valid)
    tn=sum(not r["expected"] and not pred(r) for r in valid)
    fp=sum(not r["expected"] and pred(r) for r in valid)
    fn=sum(r["expected"] and not pred(r) for r in valid)
    def pct(n,d): return f"{100*n/d:.1f}%" if d else "N/A"
    return dict(n=len(rows),valid=len(valid),tp=tp,tn=tn,fp=fp,fn=fn,
                accuracy=pct(tp+tn,len(valid)),precision=pct(tp,tp+fp),recall=pct(tp,tp+fn),
                coverage=pct(len(valid),len(rows)))

def score():
    corpus=cases()
    snapshots=json.loads((OUT/"inputs.json").read_text())
    lookup={r["id"]:r for r in snapshots}
    ids=["qwen3b","qwen7b"]
    table={k:{} for k in ids}
    setups={k:[] for k in ids}
    for file in sorted(OUT.rglob("results-*.json")):
        data=json.loads(file.read_text())
        identity=data["meta"]["model"]
        if identity not in table: continue
        setups[identity].append(data["meta"])
        for row in data["rows"]:
            cid=row["id"]
            if cid in table[identity]: raise RuntimeError("Duplicate result "+cid)
            if row.get("input_sha256")!=lookup[cid].get("input_sha256"):
                raise RuntimeError("Mismatched snapshot "+cid)
            table[identity][cid]=row
    def fmt(s):
        return f'{s["valid"]}/{s["n"]} | {s["accuracy"]} | {s["precision"]} | {s["recall"]} | {s["fp"]} | {s["fn"]}'
    lines=["# GB release classifier benchmark","",
           "150 development pages (75 eligible, 75 excluded). The original 50 are retained; 100 new source-evidence labels are provisional until human-reviewed. The separate 50-page holdout is not scored here. This is a curated regression set, not a prevalence estimate.",
           "",f"Fetched {sum('fetch_error' not in r for r in snapshots)}/{len(corpus)} identical production-parser snapshots. Missing/error results reduce coverage, not the denominator of accuracy among valid predictions.",
           "","| Classifier | Coverage | Accuracy | Precision | Recall | FP | FN |","|---|---:|---:|---:|---:|---:|---:|"]
    lines.append("| Rules only | "+fmt(stats(snapshots,lambda r:r.get("rules")))+" |")
    reports=[]
    for identity in ids:
        rows=[dict(c,**{k:v for k,v in table[identity].get(c["id"],{}).items() if k not in c}) for c in corpus]
        full=stats([r for r in rows if lookup[r["id"]].get("rules") is None],lambda r:r.get("prediction"))
        ambiguous=[r for r in rows if "fetch_error" not in lookup[r["id"]] and lookup[r["id"]]["rules"] is None]
        amb=stats(ambiguous,lambda r:r.get("prediction"))
        def hybrid(r):
            rule=lookup[r["id"]].get("rules")
            return rule if type(rule) is bool else r.get("prediction")
        pipeline=stats(rows,hybrid)
        lines.extend(["| "+identity+" on ambiguous pages | "+fmt(amb)+" |","| "+identity+" + production rules | "+fmt(pipeline)+" |"])
        valid=[r for r in rows if type(r.get("prediction")) is bool]
        cold=[r["wall_seconds"] for r in valid if r.get("cold_first_request")]
        warm=[r["wall_seconds"] for r in valid if not r.get("cold_first_request")]
        def median(a):return round(statistics.median(a),2) if a else None
        reports.append(dict(model=identity,full=full,ambiguous=amb,pipeline=pipeline,
                            cold_median_seconds=median(cold),warm_median_seconds=median(warm),
                            peak_rss_mib=max((r.get("peak_process_tree_rss_mib",0) for r in valid),default=0),
                            evidence_flags=sum(bool(r.get("evidence_flags")) for r in valid),setups=setups[identity]))
    lines+=["","## Runtime and evidence review","","| Model | Cold median (s) | Warm median (s) | Peak approx. RSS MiB | Flagged explanations |","|---|---:|---:|---:|---:|"]
    for r in reports:
        lines.append(f'| {r["model"]} | {r["cold_median_seconds"]} | {r["warm_median_seconds"]} | {r["peak_rss_mib"]} | {r["evidence_flags"]} |')
    lines+=["","Cold means first request in a shard; warm means later requests. RSS is sampled process-tree sum and can overcount shared pages. Runtime varies with runner hardware, prompt length and output length. Evidence flags are only screening hints; manually audit both correct and incorrect explanations against the input/source. No automatic evidence-accuracy claim.","","## Disagreements, errors and evidence flags",""]
    with (OUT/"comparison.csv").open("w",newline="",encoding="utf-8-sig") as f:
        writer=csv.writer(f)
        writer.writerow(["id","url","category","expected","reference_reason","rules","rules_reason","model","prediction","reason","seconds","peak_rss_mib","evidence_flags","error","input_sha256","evidence_review"])
        def safe(v):
            return "'"+v if isinstance(v,str) and v.startswith(("=","+","-","@","\t","\r")) else v
        for c in corpus:
            snap=lookup[c["id"]]
            for identity in ids:
                row=table[identity].get(c["id"],{})
                err=snap.get("fetch_error") or row.get("inference_error") or ("missing result" if "prediction" not in row and type(snap.get("rules")) is not bool else "")
                flags_text="; ".join(row.get("evidence_flags",[]))
                writer.writerow([safe(v) for v in [c["id"],c["url"],c["category"],c["expected"],c["reference_reason"],snap.get("rules"),snap.get("rules_reason"),identity,row.get("prediction"),row.get("reason"),row.get("wall_seconds"),row.get("peak_process_tree_rss_mib"),flags_text,err,snap.get("input_sha256"),""]])
                if err or (type(snap.get("rules")) is not bool and row.get("prediction")!=c["expected"]) or (type(snap.get("rules")) is bool and snap["rules"]!=c["expected"]) or flags_text:
                    # Don't interpolate model output into markdown.
                    lines.append(f'- {identity}: [{c["id"]}]({c["url"]}) — expected {c["expected"]}; predicted {snap["rules"] if type(snap.get("rules")) is bool else row.get("prediction")}; '+("error; " if err else "")+("evidence review flagged" if flags_text else ""))
    feeds=json.loads((OUT/"feed-check.json").read_text())
    lines+=["","## Live RSS redirect verification","",f'{sum("error" not in r for r in feeds)}/{len(feeds)} feeds succeeded (read-only check).']
    for f in feeds:
        if "error" in f: lines.append("- Failed: "+f["url"])
    write(OUT/"metrics.json",dict(models=reports,feeds=feeds))
    report="\n".join(lines)+"\n"
    (OUT/"report.md").write_text(report)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as f: f.write(report)
    print(report,flush=True)

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("phase",choices=("prepare","run","score"))
    p.add_argument("--shard",type=int,default=0)
    p.add_argument("--shards",type=int,default=5)
    a=p.parse_args()
    if a.phase=="prepare": prepare()
    elif a.phase=="run": run(a.shard,a.shards)
    else: score()
