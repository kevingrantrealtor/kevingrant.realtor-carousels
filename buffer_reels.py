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

Daily limits (changed 12/16/26): YouTube lets this channel post only 2 a day.
When Buffer refuses a post for a daily limit, that service WAITS until the
next day (Chicago time) instead of using up a try, and every other reel's post
to that service waits too, so nothing gives up because of the limit. Each
service is tracked on its own, so a YouTube problem never holds back TikTok.
Each run also asks Buffer which of our posts ended in error after Buffer
accepted them; those are sent again (after the wait, if it was the limit).

One YouTube post a day (Kevin's call, 12/17/26): the main feed gets up to 3
winners a day but YouTube takes only 2, so the YouTube queue kept growing.
Now YouTube gets ONE winner per Chicago day (the day of its main-feed slot):
the one with the best trial score (comments, then likes, then views). The pick
is made once every winner slotted for that day is on the main feed (or the day
is over). A day that already has a YouTube post keeps it and gets no more. The
other winners skip YouTube (marked in gave_up_on) and still go to TikTok.
"""
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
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
try:  # Buffer counts daily limits by the channel's local day
    LOCAL_TZ = ZoneInfo("America/Chicago")
except Exception:  # no time zone data on this machine: plain Central Standard Time
    LOCAL_TZ = timezone(timedelta(hours=-6))
LIMIT_WORDS = re.compile(r"daily posting limit|maximum number of posts|posts .*allows in a day", re.I)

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
              "... on PostActionSuccess { post { id status externalLink error { message } } } "
              "... on MutationError { message } } }", {"p": post})["createPost"]
    if "post" not in out:
        raise RuntimeError(f"Buffer would not make the {service} post: {out.get('message')}")
    p = out["post"]
    if p.get("status") == "error":
        # Buffer took the post but the network refused it right away (this is
        # how YouTube's daily limit showed up on 12/13 and 12/16).
        msg = (p.get("error") or {}).get("message") or "no reason given"
        raise PostFailed(f"Buffer made the {service} post but it failed: {msg}", p["id"])
    return p


class PostFailed(RuntimeError):
    def __init__(self, msg, post_id):
        super().__init__(msg)
        self.post_id = post_id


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


def tomorrow_local_utc():
    """The next midnight in Chicago, as a UTC timestamp string."""
    local = datetime.now(LOCAL_TZ)
    nxt = (local + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
    return nxt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def tries_of(rec, service):
    t = rec.get("tries")
    return t.get(service, 0) if isinstance(t, dict) else 0


def blocked(done, t):
    """{service: wait-until} for every service that is waiting out a daily limit."""
    out = {}
    for rec in done.values():
        for service, until in (rec.get("wait_until") or {}).items():
            if until > t:
                out[service] = max(out.get(service, ""), until)
    return out


def needs(rec, service):
    return not rec.get(service) and service not in (rec.get("gave_up_on") or {})


def local_day(utc):
    """The Chicago date of a UTC timestamp string."""
    at = datetime.strptime(utc[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    return at.astimezone(LOCAL_TZ).strftime("%Y-%m-%d")


def score_of(v):
    s = v.get("score") if isinstance(v.get("score"), dict) else {}
    return (s.get("comments") or 0, s.get("likes") or 0, s.get("views") or 0)


def youtube_days(reels, done, t):
    """{reel key: (day, pick)} for every main-feed winner since BUFFER_FROM.
    pick is the key that gets the day's one YouTube post, or None while the
    day is still open (a winner slotted that day has not posted yet)."""
    days = {}
    for s in reels:
        if s.get("cancelled"):
            continue
        for v in s.get("versions", []):
            slot = v.get("main_at_utc") or v.get("main_posted_at_utc")
            if not v.get("picked") and not v.get("main_media_id"):
                continue
            if not slot or v.get("trial_missed") or slot < BUFFER_FROM:
                continue
            days.setdefault(local_day(slot), []).append((f"{s['slug']}:{v['v']}", v))
    today = local_day(t)
    out = {}
    for day, group in days.items():
        sent = [k for k, _ in group if (done.get(k) or {}).get("youtube")]
        if sent:
            pick = sent[0]
        elif day < today or all(v.get("main_media_id") for _, v in group):
            posted = [(k, v) for k, v in group if v.get("main_media_id")]
            pick = max(posted, key=lambda kv: score_of(kv[1]))[0] if posted else None
        else:
            pick = None
        for k, _ in group:
            out[k] = (day, pick)
    return out


def skip_youtube(key, rec, day, pick):
    """Mark a winner as not going to YouTube because another reel is that day's pick."""
    rec.setdefault("gave_up_on", {})["youtube"] = f"YouTube gets one reel a day; {pick} is the pick for {day}"
    if isinstance(rec.get("last_error"), dict):
        rec["last_error"].pop("youtube", None)
    if isinstance(rec.get("wait_until"), dict):
        rec["wait_until"].pop("youtube", None)
        if not rec["wait_until"]:
            rec.pop("wait_until")
    print(f"{key}: skipping YouTube, {pick} is the one YouTube reel for {day}")


def due(reels, done, cut, t):
    """Reels with at least one service that can be sent right now, oldest first."""
    wait = blocked(done, t)
    yt = youtube_days(reels, done, t)
    out = []
    for s, v in sorted(winners(reels), key=lambda sv: sv[1].get("main_posted_at_utc") or ""):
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
        hold_youtube = False
        if needs(rec, "youtube"):
            day, pick = yt.get(key, (None, None))
            if pick is None:
                hold_youtube = True  # that day's pick is not made yet
            elif pick != key:
                rec = done.setdefault(key, rec)
                skip_youtube(key, rec, day, pick)
                if all(rec.get(sv) or sv in rec["gave_up_on"] for sv in SERVICES):
                    rec["finished"] = True
                    continue
        ready = [sv for sv in SERVICES if needs(rec, sv) and sv not in wait
                 and not (sv == "youtube" and hold_youtube)]
        if ready:
            out.append((key, v, ready))
    return out


def finish_if_done(rec, chans):
    if all(rec.get(sv) or sv in (rec.get("gave_up_on") or {}) for sv in chans):
        rec["finished"] = True
        rec.pop("wait_until", None)


def send(key, v, org, chans, rec, draft, only=None):
    """Post one reel to each channel it has not reached yet. Each service on its
    own: one failing never stops the other. Returns the errors, if any."""
    media = ig_media(v["main_media_id"])
    if not media.get("media_url"):
        raise RuntimeError(f"Instagram would not give the video link: {json.dumps(media)[:300]}")
    caption = media.get("caption") or v.get("caption", "")
    asset, errors = None, []
    for service, channel in chans.items():
        if rec.get(service) or (only is not None and service not in only):
            continue
        try:
            if asset is None:
                asset = upload(download(media["media_url"]), org, key.replace(":", "-") + ".mp4")
            p = create_post(channel, service, caption_for(service, caption), asset,
                            youtube_title(caption), draft)
        except Exception as e:
            if isinstance(e, PostFailed):
                rec.setdefault("failed_posts", []).append({"service": service, "post_id": e.post_id,
                                                           "at_utc": now()})
            errors.append((service, e))
            continue
        rec[service] = {"post_id": p["id"], "status": p.get("status"),
                        "link": p.get("externalLink"), "draft": draft, "at_utc": now()}
        (rec.get("wait_until") or {}).pop(service, None)
        print(f"{key}: {service} {'draft made' if draft else 'sent'} in Buffer ({p.get('status')})")
    return errors


def record_error(key, rec, service, e):
    msg = str(e)[:400]
    rec.setdefault("last_error", {})
    if not isinstance(rec["last_error"], dict):
        rec["last_error"] = {}
    rec["last_error"][service] = msg
    if LIMIT_WORDS.search(msg):
        until = tomorrow_local_utc()
        rec.setdefault("wait_until", {})[service] = until
        print(f"{key}: {service} is at its daily limit, waiting until {until} UTC (no try used)")
        return
    tries = rec.get("tries") if isinstance(rec.get("tries"), dict) else {}
    tries[service] = tries.get(service, 0) + 1
    rec["tries"] = tries
    print(f"{key}: {service} FAILED ({tries[service]} of {TRIES}). {msg}")
    if tries[service] >= TRIES:
        rec.setdefault("gave_up_on", {})[service] = "failed 3 times"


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
            for service, e in send(key, v, org, chans, {}, draft=True):
                print(f"TEST: {service} failed: {e}")
        return

    done = json.load(open(DONE, encoding="utf8")) if os.path.exists(DONE) else {}
    before = json.dumps(done, sort_keys=True)
    t = now()
    cut = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - LATE_HOURS * 3600))

    todo = due(reels, done, cut, t)
    if not todo:
        wait = blocked(done, t)
        print("buffer: nothing due" + (f" (waiting on daily limits: {wait})" if wait else ""))
    else:
        key, v, ready = todo[0]  # one reel per run, like Facebook
        rec = done.setdefault(key, {})
        try:
            org, chans = org_and_channels()
        except Exception as e:
            print(f"buffer: could not reach Buffer: {e}")
            chans = None
        if chans is not None:
            try:
                errors = send(key, v, org, chans, rec, draft=(MODE == "draft"), only=ready)
            except Exception as e:  # Instagram would not give the video
                errors = [(sv, e) for sv in ready]
            for service, e in errors:
                record_error(key, rec, service, e)
            finish_if_done(rec, chans)

    if json.dumps(done, sort_keys=True) != before:
        json.dump(done, open(DONE, "w", encoding="utf8"), indent=1, ensure_ascii=False)
        print("buffer_reels.json updated")


if __name__ == "__main__":
    main()
