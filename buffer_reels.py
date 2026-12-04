#!/usr/bin/env python3
"""Copies each main-feed reel to TikTok and YouTube Shorts through Buffer.

Kevin's call (12/4/26): every reel that wins its trials and goes to the
Instagram main feed also goes to TikTok and YouTube Shorts, through Buffer
(so neither platform's own API approval is needed). Trials never go there.

This file is ours, not the bangers skill's, so the skill's updates never
overwrite it. It runs right after the reel poster (after-reels.yml), next to
fb_reels.py, and reads reels.json without ever writing to it. What went to
Buffer is kept in buffer_reels.json.

The video comes from the Instagram post itself (its media_url), because the
reel poster deletes the GitHub copy as soon as the Instagram post is up. It is
downloaded here and uploaded to Buffer as a file.

The caption is the Instagram caption with its first line (the "Comment the
word BUDGET" ask) swapped for a link-in-bio line, because ManyChat does not
answer comments on TikTok or YouTube. YouTube also gets a title: the first
sentence of the caption's story.

BUFFER_MODE (repo variable or env):
  draft  (default) the posts land in Buffer as drafts. Nothing goes public.
  live   the posts publish right away (Buffer's shareNow).

Test run:  python3 buffer_reels.py --test
  Takes the 3 newest main-feed reels, whatever their age, and makes Buffer DRAFTS
  for them. Writes nothing to buffer_reels.json.

Needs BUFFER_API_KEY and FB_PAGE_TOKEN (repository secrets).
"""
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

GRAPH = "https://graph.facebook.com/v25.0"
BUFFER = "https://api.buffer.com"
UPLOADS = "https://uploads.buffer.com/uploads"
HERE = os.path.dirname(os.path.abspath(__file__))
REELS = os.path.join(HERE, "reels.json")
DONE = os.path.join(HERE, "buffer_reels.json")

FB_TOKEN = (os.environ.get("FB_PAGE_TOKEN") or "").strip()
KEY = (os.environ.get("BUFFER_API_KEY") or "").strip()
MODE = (os.environ.get("BUFFER_MODE") or "draft").strip().lower()
TEST = "--test" in sys.argv

BUFFER_FROM = "2026-12-05T00:00:00"  # main-feed reels before this never go to Buffer
LATE_HOURS = 24
TRIES = 3
SERVICES = ("tiktok", "youtube")
YOUTUBE_CATEGORY = "22"              # People & Blogs

FIRST_LINE = {
    "tiktok": "The towns and homes that fit your budget are at the link in my bio 👇",
    "youtube": "The towns and homes that fit your budget are at the link on my channel 👇",
}


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())


def request(url, data=None, headers=None, timeout=120):
    req = urllib.request.Request(url, data=data, headers=headers or {},
                                 method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode()
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode())
        except Exception:
            return {"error": {"message": f"HTTP {e.code}"}}
    except Exception as e:
        return {"error": {"message": str(e)}}


# ---------- Instagram ----------

def ig_media(media_id):
    q = urllib.parse.urlencode({"fields": "media_url,caption", "access_token": FB_TOKEN})
    return request(f"{GRAPH}/{media_id}?{q}")


def download(url):
    try:
        with urllib.request.urlopen(url, timeout=300) as r:
            return r.read()
    except Exception as e:
        raise RuntimeError(f"could not download the video from Instagram: {e}")


# ---------- Buffer ----------

def gql(query, variables=None):
    out = request(BUFFER, json.dumps({"query": query, "variables": variables or {}}).encode(),
                  {"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"})
    if out.get("errors") or "error" in out:
        msg = (out.get("errors") or [out.get("error")])[0] or {}
        raise RuntimeError(f"Buffer said: {msg.get('message') or json.dumps(out)[:300]}")
    return out.get("data") or {}


def org_and_channels():
    """(organization id, {service: channel id}) for TikTok and YouTube."""
    orgs = gql("query { account { organizations { id name } } }")["account"]["organizations"]
    if not orgs:
        raise RuntimeError("Buffer shows no organization on this account")
    org = orgs[0]["id"]
    chans = gql("query { channels(input: { organizationId: %s }) "
                "{ id service isQueuePaused } }" % json.dumps(org))["channels"]
    found = {}
    for c in chans:
        if c["service"] in SERVICES and c["service"] not in found:
            found[c["service"]] = c["id"]
    missing = [s for s in SERVICES if s not in found]
    if missing:
        print(f"buffer: no {' or '.join(missing)} channel connected in Buffer, skipping it")
    return org, found


def upload(video, org, name):
    """Upload the file to Buffer and wait until it is ready. Returns the asset id."""
    meta = ",".join(f"{k} {base64.b64encode(v.encode()).decode()}"
                    for k, v in (("filename", name), ("organizationId", org)))
    asset = request(UPLOADS, video, {
        "Authorization": f"Bearer {KEY}", "Tus-Resumable": "1.0.0",
        "Content-Type": "application/offset+octet-stream",
        "Upload-Length": str(len(video)), "Upload-Metadata": meta}, timeout=600)
    aid = asset.get("id")
    if not aid:
        raise RuntimeError(f"Buffer would not take the video: {json.dumps(asset)[:300]}")
    status, wait = asset.get("status"), 5
    for _ in range(12):
        if status == "ready":
            return aid
        if status == "failed":
            raise RuntimeError("Buffer could not process the video")
        time.sleep(wait)
        wait = min(wait * 2, 60)
        edges = gql("query { assets(input: { organizationId: %s, ids: [%s] }) "
                    "{ edges { node { id status } } } }"
                    % (json.dumps(org), json.dumps(aid)))["assets"]["edges"]
        status = edges[0]["node"]["status"] if edges else status
    raise RuntimeError("Buffer was still processing the video after about 8 minutes")


def create_post(channel, service, text, asset, title, draft):
    post = {"channelId": channel, "text": text, "schedulingType": "automatic",
            "mode": "shareNow", "needsApproval": False, "saveToDraft": draft,
            "assets": [{"video": {"id": asset}}]}
    if service == "youtube":
        post["metadata"] = {"youtube": {"title": title, "categoryId": YOUTUBE_CATEGORY,
                                        "privacy": "public", "madeForKids": False,
                                        "type": "short"}}
    out = gql("mutation($p: CreatePostInput!) { createPost(input: $p) { "
              "... on PostActionSuccess { post { id status externalLink } } "
              "... on MutationError { message } } }", {"p": post})["createPost"]
    if "post" not in out:
        raise RuntimeError(f"Buffer would not make the {service} post: {out.get('message')}")
    return out["post"]


# ---------- captions ----------

def paragraphs(caption):
    return [p.strip() for p in re.split(r"\n\s*\n", caption or "") if p.strip()]


def caption_for(service, caption):
    """Instagram caption with its keyword line swapped for the link line."""
    parts = paragraphs(caption)
    if parts and re.search(r"comment the word", parts[0], re.I):
        parts = parts[1:]
    return "\n\n".join([FIRST_LINE[service]] + parts)


def youtube_title(caption):
    parts = paragraphs(caption)
    if parts and re.search(r"comment the word", parts[0], re.I):
        parts = parts[1:]
    story = parts[0] if parts else "DFW news"
    first = re.split(r"(?<=[.!?])\s", story)[0]
    if len(first) > 100:
        first = first[:97].rsplit(" ", 1)[0] + "..."
    return first


# ---------- what is due ----------

def winners(reels):
    for s in reels:
        for v in s.get("versions", []):
            if v.get("main_media_id") and not v.get("trial_missed"):
                yield s, v


def due(reels, done, cut):
    out = []
    for s, v in winners(reels):
        at = v.get("main_posted_at_utc") or ""
        key = f"{s['slug']}:{v['v']}"
        if at < BUFFER_FROM:
            continue
        rec = done.get(key, {})
        if rec.get("finished") or rec.get("gave_up"):
            continue
        if at < cut and not rec:
            done[key] = {"gave_up": "more than a day late, not sent to Buffer"}
            continue
        out.append((key, v))
    return out


def send(key, v, org, chans, rec, draft):
    """Post one reel to every channel it has not reached yet."""
    media = ig_media(v["main_media_id"])
    if not media.get("media_url"):
        raise RuntimeError(f"Instagram would not give the video link: {json.dumps(media)[:300]}")
    caption = media.get("caption") or v.get("caption", "")
    asset = None
    for service, channel in chans.items():
        if rec.get(service):
            continue
        if asset is None:
            asset = upload(download(media["media_url"]), org, key.replace(":", "-") + ".mp4")
        p = create_post(channel, service, caption_for(service, caption), asset,
                        youtube_title(caption), draft)
        rec[service] = {"post_id": p["id"], "status": p.get("status"),
                        "link": p.get("externalLink"), "draft": draft, "at_utc": now()}
        print(f"{key}: {service} {'draft made' if draft else 'sent'} in Buffer ({p.get('status')})")


def main():
    if not KEY:
        sys.exit("BUFFER_API_KEY is not set on this repo.")
    if not FB_TOKEN:
        sys.exit("FB_PAGE_TOKEN is not set on this repo.")
    if MODE not in ("draft", "live"):
        sys.exit(f"BUFFER_MODE must be draft or live, not {MODE!r}")
    if not os.path.exists(REELS):
        print("no reels.json yet, nothing to do")
        return
    reels = json.load(open(REELS, encoding="utf8"))

    if TEST:
        newest = sorted(winners(reels), key=lambda sv: sv[1].get("main_posted_at_utc") or "")[-3:]
        if not newest:
            sys.exit("no main-feed reel to test with")
        org, chans = org_and_channels()
        for s, v in newest:
            key = f"{s['slug']}:{v['v']}"
            print(f"TEST: making Buffer drafts for {key} (nothing goes public, nothing is recorded)")
            send(key, v, org, chans, {}, draft=True)
        return

    done = json.load(open(DONE, encoding="utf8")) if os.path.exists(DONE) else {}
    before = json.dumps(done, sort_keys=True)
    cut = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - LATE_HOURS * 3600))

    todo = due(reels, done, cut)
    if not todo:
        print("buffer: nothing due")
    else:
        key, v = todo[0]  # one per run, like Facebook
        rec = done.setdefault(key, {})
        try:
            org, chans = org_and_channels()
            send(key, v, org, chans, rec, draft=(MODE == "draft"))
            if all(rec.get(s) for s in chans):
                rec["finished"] = True
        except Exception as e:
            rec["tries"] = rec.get("tries", 0) + 1
            rec["last_error"] = str(e)[:400]
            print(f"{key}: Buffer FAILED ({rec['tries']} of {TRIES}). {e}")
            if rec["tries"] >= TRIES:
                rec["gave_up"] = "failed 3 times"

    if json.dumps(done, sort_keys=True) != before:
        json.dump(done, open(DONE, "w", encoding="utf8"), indent=1, ensure_ascii=False)
        print("buffer_reels.json updated")


if __name__ == "__main__":
    main()
