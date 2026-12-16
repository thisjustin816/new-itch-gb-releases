"""Score the production classifier against the labeled pages in evaluation/labels.json."""
import argparse
import json
import os
import time
from pathlib import Path

import bot
import classifier

ROOT=Path(__file__).resolve().parent
OUT=ROOT/"evaluation-output"

def fetch(url):
    # itch rate-limits bursts; wait and retry instead of losing the case.
    for attempt in range(4):
        try:
            return bot.page_data(url)
        except bot.RateLimited:
            if attempt==3: raise
            time.sleep(60*(attempt+1))

def score(rows):
    done=[r for r in rows if r.get("prediction") is not None]
    tp=sum(r["prediction"] and r["expected"] for r in done)
    fp=sum(r["prediction"] and not r["expected"] for r in done)
    fn=sum(not r["prediction"] and r["expected"] for r in done)
    pct=lambda a,b: f"{100*a/b:.1f}%" if b else "n/a"
    return dict(coverage=f"{len(done)}/{len(rows)}",accuracy=pct(len(done)-fp-fn,len(done)),
                precision=pct(tp,tp+fp),recall=pct(tp,tp+fn),fp=fp,fn=fn)

def report(rows,model_id):
    lines=["# Classifier evaluation","",f"Model: {model_id or 'not used (rules only)'}","",
           "| Split | Coverage | Accuracy | Precision | Recall | FP | FN |","|---|---:|---:|---:|---:|---:|---:|"]
    for split in sorted({r["split"] for r in rows}):
        s=score([r for r in rows if r["split"]==split])
        lines.append(f"| {split} | {s['coverage']} | {s['accuracy']} | {s['precision']} | {s['recall']} | {s['fp']} | {s['fn']} |")
    misses=[r for r in rows if r.get("prediction") is not None and r["prediction"]!=r["expected"]]
    if misses:
        lines+=["","## Misses",""]
        for r in misses:
            lines.append(f"- [{r['split']}] [{r['url']}]({r['url']}) expected {r['expected']}, got {r['prediction']} by {r['source']}: {r['reason'][:300]}")
    errors=[r for r in rows if r.get("error")]
    if errors:
        lines+=["","## Not scored",""]+[f"- {r['url']}: {r['error'][:200]}" for r in errors]
    return "\n".join(lines)+"\n"

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--split",choices=("development","holdout","all"),default="development")
    parser.add_argument("--rules-only",action="store_true")
    args=parser.parse_args()
    labels=json.loads((ROOT/"evaluation/labels.json").read_text())
    rows=[dict(r) for r in labels if args.split=="all" or r["split"]==args.split]
    pending=[]
    for r in rows:
        try:
            page=fetch(r["url"])
        except Exception as e:
            r["error"]=f"fetch: {e}"
            continue
        result=classifier.rule(page)
        if result is None:
            pending.append((r,page))
        else:
            r.update(prediction=result[0],reason=result[1],source="rules")
        print(r["id"],"rules",None if result is None else result[0],flush=True)
    model=None
    if pending and not args.rules_only:
        model=classifier.Classifier()
        try:
            model.ensure()
            for r,page in pending:
                start=time.monotonic()
                try:
                    verdict,reason=model.classify(page)
                    r.update(prediction=verdict,reason=reason,source="model")
                except Exception as e:
                    r["error"]=f"model: {e}"
                r["seconds"]=round(time.monotonic()-start,1)
                print(r["id"],"model",r.get("prediction"),r["seconds"],flush=True)
        finally:
            model.close()
    for r,_ in pending:
        if args.rules_only: r["error"]="needs model (rules-only run)"
    OUT.mkdir(exist_ok=True)
    (OUT/"results.json").write_text(json.dumps(rows,ensure_ascii=False,indent=1)+"\n")
    text=report(rows,model.identity if model else None)
    (OUT/"report.md").write_text(text)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as f: f.write(text)
    print(text)

if __name__=="__main__":
    main()
