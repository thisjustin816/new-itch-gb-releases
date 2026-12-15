"""Verify Bluesky app password and account DID without posting, uploading or printing tokens."""
import os
import requests
from urllib.parse import urlsplit

EXPECTED_DID="did:plc:ea7yv3c4j6wi46ma2dqbyfu5"
def main():
    handle=os.environ.get("BLUESKY_HANDLE")
    password=os.environ.get("BLUESKY_APP_PASSWORD")
    if not handle or not password:
        raise SystemExit("Required repository secrets missing")
    # Check exact deployment state without logging arbitrary variable strings.
    for name in ("ARCHIVE_READY","BOT_ENABLED","PUBLISH_ENABLED"):
        val=os.environ.get(name,"").lower()
        print(name, val if val in ("true","false") else "unset or invalid")
    for name in ("MAX_POSTS","MAX_CLASSIFICATIONS"):
        val=os.environ.get(name,"")
        print(name, val if val.isdecimal() and len(val)<=4 else "default or invalid")
    if os.environ.get("BOT_ENABLED","").lower()=="true" or os.environ.get("PUBLISH_ENABLED","").lower()=="true":
        raise SystemExit("Disable scheduled scanning and publishing before cutover verification")
    s=requests.Session()
    url="https://bsky.social/xrpc/com.atproto.server.createSession"
    try:
        r=s.post(url,json={"identifier":handle,"password":password},timeout=30,allow_redirects=False)
        if r.status_code!=200:raise SystemExit("Bluesky authentication failed: HTTP "+str(r.status_code))
        data=r.json()
        access=data.get("accessJwt");refresh=data.get("refreshJwt")
        if not access or not refresh:raise SystemExit("Session response missing tokens")
        try:
            if data.get("did")!=EXPECTED_DID:raise SystemExit("App password authenticated the wrong account")
            pds="https://bsky.social"
            for svc in (data.get("didDoc") or {}).get("service",[]):
                if svc.get("id","").endswith("#atproto_pds"):
                    p=urlsplit(svc.get("serviceEndpoint",""))
                    if p.scheme=="https" and p.hostname and p.hostname.endswith(".bsky.network") and not p.username and not p.password and p.port in (None,443) and not p.query and not p.fragment:
                        pds="https://"+p.netloc
                    break
            verify=s.get(pds+"/xrpc/com.atproto.server.getSession",headers={"Authorization":"Bearer "+access},timeout=30,allow_redirects=False)
            if verify.status_code!=200 or verify.json().get("did")!=EXPECTED_DID:raise SystemExit("Session verification failed")
            print("Authentication verified for expected Game Boy release account. No posts or uploads created.")
        finally:
            # Revoke only the temporary session created for this verification.
            try:
                close=s.post("https://bsky.social/xrpc/com.atproto.server.deleteSession",headers={"Authorization":"Bearer "+refresh},timeout=15,allow_redirects=False)
                print("Temporary session revocation HTTP",close.status_code)
            except requests.RequestException:
                print("Temporary session revocation unavailable")
    except requests.RequestException:
        raise SystemExit("Bluesky network request failed")
if __name__=="__main__":main()
