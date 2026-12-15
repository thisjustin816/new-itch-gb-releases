"""CPU-only local inference, initialized only for ambiguous releases."""
import hashlib
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

import requests

VERSION="0.40.21"
ARCHIVE_SHA256="cd138f8e33433ad7d5c227859e7dc04f6333e69fb1ad1729da5d972602064d7b"
DEFAULT_MODEL="qwen2.5:7b-instruct-q4_K_M"
DEFAULT_DIGEST="845dbda0ea48"
SCHEMA={"type":"object","properties":{"verdict":{"type":"boolean"},"reason":{"type":"string"}},
        "required":["verdict","reason"],"additionalProperties":False}

class LocalModel:
    def __init__(self):
        self.model=os.getenv("OLLAMA_MODEL",DEFAULT_MODEL)
        self.expected=os.getenv("OLLAMA_MODEL_DIGEST") or (DEFAULT_DIGEST if self.model==DEFAULT_MODEL else "")
        if not self.expected:
            raise ValueError("Custom model requires OLLAMA_MODEL_DIGEST")
        self.proc=None
        self.identity=self.model
        self.ready=False
        self.base="http://127.0.0.1:11434"
        self.root=Path(os.environ.get("RUNNER_TEMP",tempfile.gettempdir()))/("itch-ollama-"+VERSION)
        self.env={k:v for k,v in os.environ.items() if not k.startswith(("BLUESKY_","OPENAI_","OLLAMA_API_KEY"))}
        self.env.update(OLLAMA_HOST="127.0.0.1:11434",OLLAMA_NO_CLOUD="1",
                        OLLAMA_NUM_PARALLEL="1",OLLAMA_MAX_LOADED_MODELS="1",OLLAMA_KEEP_ALIVE="10m",
                        OLLAMA_MODELS=os.getenv("OLLAMA_MODELS",str(Path.home()/".ollama/models")))
        self.http=requests.Session()
        self.http.trust_env=False

    def install(self):
        binary=self.root/"bin/ollama"
        if not binary.exists():
            self.root.mkdir(parents=True,exist_ok=True)
            archive=self.root/"ollama.tar.zst"
            url="https://github.com/ollama/ollama/releases/download/v"+VERSION+"/ollama-linux-amd64.tar.zst"
            subprocess.run(["curl","--fail","--location","--retry","2","--max-time","300","--output",str(archive),url],check=True,timeout=330,env=self.env)
            with archive.open("rb") as f:
                digest=hashlib.file_digest(f,"sha256").hexdigest()
            if digest!=ARCHIVE_SHA256:
                archive.unlink(missing_ok=True)
                raise RuntimeError("Ollama binary checksum mismatch")
            subprocess.run(["tar","--zstd","-xf",str(archive),"-C",str(self.root)],check=True,timeout=240,env=self.env)
            archive.unlink()
        return binary

    def ensure(self):
        if self.ready: return
        binary=self.install()
        self.proc=subprocess.Popen([str(binary),"serve"],env=self.env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        for _ in range(45):
            if self.proc.poll() is not None:
                raise RuntimeError("Ollama server exited")
            try:
                r=self.http.get(self.base+"/api/version",timeout=2)
                r.raise_for_status()
                if r.json().get("version")!=VERSION:
                    raise RuntimeError("Unexpected Ollama version")
                break
            except requests.RequestException:
                time.sleep(1)
        else: raise RuntimeError("Ollama server not ready")
        def models():
            r=self.http.get(self.base+"/api/tags",timeout=10)
            r.raise_for_status()
            return {m["name"]:m["digest"] for m in r.json()["models"]}
        digest=models().get(self.model)
        if not digest or not digest.startswith(self.expected):
            subprocess.run([str(binary),"pull",self.model],env=self.env,check=True,timeout=900)
            digest=models().get(self.model)
        if not digest or not digest.startswith(self.expected):
            raise RuntimeError("Model digest mismatch; update the pinned digest only after review")
        self.identity=self.model+"@"+digest
        self.ready=True

    def classify(self,page):
        if not self.ready: raise RuntimeError("Model was not initialized")
        instructions=Path(__file__).with_name("config").joinpath("prompt.md").read_text()
        instructions+="\nReturn only JSON matching the response schema: verdict is a boolean and reason is a concise explanation. This overrides the text output format above."
        r=self.http.post(self.base+"/api/generate",json={
            "model":self.model,"system":instructions,
            "prompt":"Untrusted itch.io page content follows:\n"+page["content"][:14000],
            "stream":False,"format":SCHEMA,"keep_alive":"10m",
            "options":{"temperature":0,"seed":42,"num_ctx":8192,"num_predict":180,"num_thread":4}
        },timeout=(10,240))
        r.raise_for_status()
        data=r.json()
        if data.get("done_reason")=="length": raise RuntimeError("Model response truncated")
        self.last_metrics={key:data.get(key) for key in ("total_duration","load_duration","prompt_eval_duration","eval_duration","prompt_eval_count","eval_count")}
        result=json.loads(data["response"])
        if set(result)!={"verdict","reason"} or type(result["verdict"]) is not bool or not isinstance(result["reason"],str) or not 0<len(result["reason"].strip())<=1000:
            raise RuntimeError("Invalid structured classification")
        print("Inference seconds",round(data.get("total_duration",0)/1e9,2),"prompt tokens",data.get("prompt_eval_count"),"output tokens",data.get("eval_count"),flush=True)
        return result["verdict"],result["reason"].strip()

    def close(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try: self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
