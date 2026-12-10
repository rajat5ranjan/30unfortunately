#!/usr/bin/env python3
"""
publish.py — Instagram carousel publishing via the official Graph API.

    python3 publish.py check                     token, rate limit, queue depth
    python3 publish.py queue --ids p001,p002     add approved posts to the queue
    python3 publish.py next --dry-run            show what would publish
    python3 publish.py next                      publish the next queued post
    python3 publish.py insights                  pull metrics for published posts
    python3 publish.py due                       is a publish slot open right now?
    python3 publish.py wait [--max 330]          sleep until the next unused window opens
    python3 publish.py ab                        carousel vs reel, so far
    python3 publish.py styles                    reel style vs reel style (v2)
    python3 publish.py phases                    v1 (the 70-day test) vs v2
    python3 publish.py refresh-token             extend the 60-day token

Every post ships as a reel (store.format_for). The carousel-vs-reel
experiment is over; `ab` still reads out the history.

A carousel is a three-step dance: a container per slide, a CAROUSEL container
holding their ids, then media_publish. A reel is one container and a longer
wait, because Meta has to transcode the video. Meta downloads each image from a public
HTTPS URL — there is no byte upload — so the slides must already be live on
GitHub Pages before this runs. `check` and `next` both verify that first.

stdlib only, so the scheduled job needs no install step.
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from datetime import time as TimeOfDay   # NOT `time`: that is the stdlib module
                                         # this file polls with, and shadowing it
                                         # breaks every publish, not just reels
from typing import Any, Dict, List, Optional, Tuple

import envfile
import metrics
import notify
import store

ROOT = os.path.dirname(os.path.abspath(__file__))
GRAPH = "https://graph.instagram.com"
API_VERSION = "v23.0"
TIMEOUT = 60

MEDIA_METRICS = ["reach", "views", "likes", "comments", "saved", "shares",
                 "total_interactions"]

# Reel-only, and asking for them on a carousel does not return null — it 400s
# the WHOLE call: "The Media Insights API does not support the
# ig_reels_avg_watch_time metric for this media product type." Appending these
# to MEDIA_METRICS would therefore have stopped every carousel reporting
# anything at all, silently, while looking like a one-line addition.
#
# Both arrive in milliseconds.
REEL_METRICS = ["ig_reels_avg_watch_time", "ig_reels_video_view_total_time"]

WATCH_COLUMN = {"ig_reels_avg_watch_time": "avg_watch_ms",
                "ig_reels_video_view_total_time": "watch_total_ms"}


# ------------------------------------------------------------------------ env
def need(key: str) -> str:
    v = os.environ.get(key)
    if not v:
        sys.exit("%s is not set. See .env.example." % key)
    return v


def ig_user() -> str:
    """The numeric id, or 'me' — the Graph API accepts either."""
    return os.environ.get("IG_USER_ID") or "me"


# ----------------------------------------------------------------------- http
class GraphError(RuntimeError):
    pass


def _request(method: str, url: str, params: Dict[str, Any]) -> Dict[str, Any]:
    data = urllib.parse.urlencode(params).encode() if method == "POST" else None
    if method == "GET":
        url = "%s?%s" % (url, urllib.parse.urlencode(params))
    req = urllib.request.Request(url, data=data, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        try:
            err = json.loads(body).get("error", {})
            msg = "%s (code %s, subcode %s)" % (
                err.get("message", body), err.get("code"), err.get("error_subcode"))
        except ValueError:
            msg = "HTTP %s: %s" % (e.code, body[:400])
        raise GraphError(msg) from None
    except urllib.error.URLError as e:
        # A timeout or reset says nothing about whether Meta acted on the call.
        # It has to surface as a GraphError so cmd_next's handler sees it and
        # leaves an in-flight publish parked for reconciliation.
        raise GraphError("no reply from %s (%s)" % (GRAPH, e.reason)) from None


def get(path: str, token: str, **params: Any) -> Dict[str, Any]:
    params["access_token"] = token
    return _request("GET", "%s/%s/%s" % (GRAPH, API_VERSION, path.lstrip("/")), params)


def post(path: str, token: str, **params: Any) -> Dict[str, Any]:
    params["access_token"] = token
    return _request("POST", "%s/%s/%s" % (GRAPH, API_VERSION, path.lstrip("/")), params)


def wait_for_container(container_id: str, token: str, label: str,
                       timeout: int = 180, interval: int = 5) -> None:
    """Block until a media container is FINISHED.

    Container creation is asynchronous: Meta downloads the image from its public
    URL and processes it in the background. Calling media_publish before every
    container reports FINISHED fails with 'Media ID is not available' (9007 /
    2207027). Locally the round-trip latency usually hides this; on a CI runner
    it does not.
    """
    deadline = time.time() + timeout
    status = "UNKNOWN"
    while time.time() < deadline:
        r = get(container_id, token, fields="status_code,status")
        status = r.get("status_code", "UNKNOWN")
        if status == "FINISHED":
            return
        if status in ("ERROR", "EXPIRED"):
            raise GraphError("%s %s: %s — %s"
                             % (label, container_id, status, r.get("status", "")))
        time.sleep(interval)
    raise GraphError("%s %s still %s after %ds"
                     % (label, container_id, status, timeout))


def url_is_live(url: str) -> bool:
    """Meta fetches the image itself; if this 404s, publishing fails opaquely."""
    req = urllib.request.Request(url, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


# ------------------------------------------------------------------- slide urls
def cfg(key: str, default: Any = None) -> Any:
    with open(os.path.join(ROOT, "config.json")) as f:
        return json.load(f).get(key, default)


def _cfg(key: str) -> str:
    return cfg(key).rstrip("/")


# ------------------------------------------------------------------- windows
def local_now() -> datetime:
    """Now, in the account's own timezone, as a naive datetime.

    A fixed offset rather than a timezone name: IST has no daylight saving, so
    this is exactly correct and does not need a tz database to be present.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(
        minutes=int(cfg("publish_utc_offset_minutes", 330)))


def _hhmm(s: str) -> TimeOfDay:
    h, m = s.split(":")
    return TimeOfDay(int(h), int(m))


def current_window(now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """The publish window we are inside, if any.

    Scheduled workflows on GitHub are best-effort — they queue under load and
    are dropped outright when it is heavy. Aiming a cron at a minute does not
    work; on 2026-09-18 the 08:40 slot never ran at all. So the job polls and
    the window is the thing that is aimed.
    """
    now = now or local_now()
    for w in cfg("publish_windows", []):
        if _hhmm(w["after"]) <= now.time() < _hhmm(w["before"]):
            return w
    return None


def window_post(conn, w: Dict[str, Any], now: Optional[datetime] = None) -> Optional[str]:
    """The id of what published in this window today, or None."""
    now = now or local_now()
    off = timedelta(minutes=int(cfg("publish_utc_offset_minutes", 330)))
    a, b = _hhmm(w["after"]), _hhmm(w["before"])
    for row in store.published(conn):
        if not row["published_at"]:
            continue
        try:
            at = datetime.fromisoformat(row["published_at"]).replace(
                tzinfo=None) + off
        except ValueError:
            continue
        if at.date() == now.date() and a <= at.time() < b:
            return row["id"] or "?"
    return None


def window_used(conn, w: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    """Has something already published in this window today?

    This is what makes polling safe: every poll inside an open window tries,
    and the first one that finds the slot empty fills it.
    """
    return window_post(conn, w, now) is not None


def todays_windows(conn, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Each window today with its state, for the Pages site: posted (and what),
    open, later, or missed."""
    now = now or local_now()
    out = []
    for w in sorted(cfg("publish_windows", []), key=lambda x: x["after"]):
        pid = window_post(conn, w, now)
        if pid:
            state = "posted"
        elif now.time() < _hhmm(w["after"]):
            state = "later"
        elif now.time() < _hhmm(w["before"]):
            state = "open"
        else:
            state = "missed"
        out.append(dict(w, state=state, post=pid))
    return out


def upcoming_slots(conn, n: int, now: Optional[datetime] = None) -> List[Tuple[datetime, Dict[str, Any]]]:
    """(day, window) for the next n posts, in order, if every window from now
    on is filled: today's open and later ones first, then the days after."""
    now = now or local_now()
    wins = sorted(cfg("publish_windows", []), key=lambda x: x["after"])
    out = [(now, dict(w, state=w["state"])) for w in todays_windows(conn, now)
           if w["state"] in ("open", "later")]
    day = now
    while len(out) < n and wins:
        day = day + timedelta(days=1)
        out += [(day, w) for w in wins]
    return out[:n]


def last_publish_local(conn) -> Optional[datetime]:
    """When anything last went out, in account-local time. None if nothing has."""
    off = timedelta(minutes=int(cfg("publish_utc_offset_minutes", 330)))
    best = None
    for row in store.published(conn):
        if not row["published_at"]:
            continue
        try:
            at = datetime.fromisoformat(row["published_at"]).replace(tzinfo=None) + off
        except ValueError:
            continue
        if best is None or at > best:
            best = at
    return best


def too_soon(conn, now: Optional[datetime] = None) -> int:
    """Minutes still owed before the next post, or 0 if it can go now.

    The windows had to be widened because GitHub delivers roughly one scheduled
    poll every few hours, not the seventy-two a day the cron asks for — and a
    window only catches a poll if it is wide. Widening the deadlines put the end
    of one window within an hour of the start of the next, so two posts could
    land back to back, which is the one thing that reliably costs reach: they
    compete for the same audience in the same hour.

    Deliberately not applied to --now. That button means now.
    """
    now = now or local_now()
    gap = int(cfg("min_publish_gap_minutes", 90))
    last = last_publish_local(conn)
    if last is None:
        return 0
    mins = (now - last).total_seconds() / 60.0
    return int(gap - mins) if 0 <= mins < gap else 0


def _alert(msg: str) -> None:
    """Loud on the console, and on the Actions run page where it will be read."""
    print("!! %s" % msg.replace("\n", "\n   "), file=sys.stderr)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        try:
            with open(path, "a") as f:
                f.write("### Missed slot risk\n\n%s\n" % msg)
        except OSError:
            pass


def next_wait(conn, now: Optional[datetime] = None,
              max_minutes: int = 330) -> Optional[Tuple[float, Dict[str, Any]]]:
    """(seconds to sleep, window) for the window this run should serve, or None.

    GitHub delivers two or three runs a day per workflow on this repo whatever
    the cron asks for: since 2026-11-27 the every-20-minutes publish poll ran 8
    times in ~280 attempts, about as often as the six-a-day generate cron. So a
    run cannot wait for a window to come to it. A run that lands inside an
    unused window serves it now (0 seconds); one that lands up to max_minutes
    before an unused window sleeps until it opens. Only today's windows count:
    the local date rolls over at midnight, so a 03:00 run sees the morning one.
    """
    now = now or local_now()
    w = current_window(now)
    if w and not window_used(conn, w, now):
        return 0.0, w
    for x in sorted(cfg("publish_windows", []), key=lambda x: x["after"]):
        a = _hhmm(x["after"])
        start = now.replace(hour=a.hour, minute=a.minute, second=0, microsecond=0)
        if start <= now or window_used(conn, x, now):
            continue
        secs = (start - now).total_seconds()
        if secs <= max_minutes * 60:
            return secs, x
        return None
    return None


def cmd_wait(args: argparse.Namespace) -> int:
    """Sleep until the next unused window opens; exit 1 if none is close enough.

    Holds no lock and touches nothing: the publish job after it checks out
    afresh and asks `due` again, so two waiters that wake together still
    publish once.
    """
    now = local_now()
    got = next_wait(store.connect(), now, args.max)
    if got is None:
        print("%s — no unused window opens in the next %d min"
              % (now.strftime("%H:%M"), args.max))
        return 1
    secs, w = got
    if secs > 0:
        print("%s — sleeping %d min for the %s window (%s)"
              % (now.strftime("%H:%M"), int(secs // 60), w["name"], w["after"]))
        sys.stdout.flush()
        time.sleep(secs + 5)
    print("%s window is open" % w["name"])
    return 0


def cmd_due(args: argparse.Namespace) -> int:
    """Exit 0 if a slot is open. Cheap: no API calls, no mailbox."""
    now = local_now()
    w = current_window(now)
    if not w:
        nxt = sorted(x["after"] for x in cfg("publish_windows", []))
        print("%s — outside the publish windows (%s)"
              % (now.strftime("%H:%M"), ", ".join(nxt)))
        return 1
    conn = store.connect()
    if window_used(conn, w, now):
        print("%s — the %s window already published today"
              % (now.strftime("%H:%M"), w["name"]))
        return 1
    wait = too_soon(conn, now)
    if wait:
        print("%s — %s window is open, but the last post was too recent; "
              "%d min to go" % (now.strftime("%H:%M"), w["name"], wait))
        return 1
    print("%s — %s window is open (%s-%s)"
          % (now.strftime("%H:%M"), w["name"], w["after"], w["before"]))
    return 0


def slide_urls(post_id: str, n_slides: int) -> List[str]:
    base = _cfg("pages_base_url")
    return ["%s/media/%s/%d.png" % (base, post_id, i + 1) for i in range(n_slides)]


def reel_url(post_id: str) -> str:
    """The rendered reel, on a GitHub Release rather than in the repo."""
    return "%s/%s.mp4" % (_cfg("reels_base_url"), post_id)


def cover_url(post_id: str) -> str:
    """The reel's own 9:16 cover.

    NOT the carousel's slide 1. That is 1080x1350 against a 1080x1920 cover
    frame, and Instagram makes up the difference by scaling to fill and
    cropping — the text arrives oversized and running off the tile.
    """
    return "%s/%s-cover.jpg" % (_cfg("reels_base_url"), post_id)


def keywords_of(row) -> List[str]:
    try:
        return [k for k in json.loads(row["keywords"] or "[]") if k]
    except (ValueError, TypeError, IndexError, KeyError):
        return []


def full_caption(row, brand: bool = True) -> str:
    """The caption as Instagram receives it: the joke, then the search terms.

    The hashtags go on their own line and nowhere near the joke. Instagram
    indexes the caption, so the temptation is to write a searchable sentence
    into it — which is a subtitle, and a subtitle tells the reader they did
    not have to read the post. Three tags on line three cost nothing.

    A function rather than a column because reconcile() identifies a
    published post by its caption, and the string sent and the string
    searched for have to be produced by the same code.
    """
    base = (row["caption"] or "").strip()
    tags = []
    for k in keywords_of(row):
        t = "#" + re.sub(r"[^a-z0-9]", "", k.lower())
        if len(t) > 2 and t not in tags:
            tags.append(t)
    # Since 2026-12-01 one of the three is fixed: the same tag on every post,
    # so the account adds up under one search term instead of being spread
    # over a hundred one-off keywords. It goes last, after the two that say
    # what this post is about. brand=False is the old shape, kept because
    # reconcile() must still recognise a post captioned before the change.
    fixed = "#" + cfg("brand_hashtag", "") if brand else "#"
    if len(fixed) > 1:
        tags = [t for t in tags if t != fixed][:2] + [fixed]
    else:
        tags = tags[:3]
    return "%s\n\n%s" % (base, " ".join(tags)) if tags else base


def alt_text_for(row, text: str, n: int, total: int) -> str:
    """What a screen reader says, and what the search index reads.

    The image IS text, so the only honest description of it is that text —
    which happens to be the same words somebody would search for. One
    artefact doing both jobs, and neither of them costs the joke anything,
    because nobody reading the post ever sees this.
    """
    body = " ".join((text or "").split())
    alt = "Slide %d of %d, text on a plain card: \u201c%s\u201d" % (n, total, body)
    kws = keywords_of(row)
    if kws:
        alt += ". A post about %s." % ", ".join(kws)
    return alt[:990]


def recent_feed(token: str, ig_id: str) -> Dict[str, Dict[str, Any]]:
    """The account's latest posts, keyed by caption — a caption is unique per
    post, which makes it the join. Raises rather than answer "absent" when the
    API returns an empty page for an account that has posts: an empty reply is
    the API failing, and "absent" is the answer that double-posts."""
    data = get("%s/media" % ig_id, token, fields="id,caption,permalink",
               limit=25).get("data") or []
    if not data:
        me = get(ig_id, token, fields="media_count")
        if int(me.get("media_count") or 0) > 0:
            raise GraphError(
                "the feed came back empty for an account with %s posts, so "
                "what is already live cannot be determined" % me.get("media_count"))
    return dict(((m.get("caption") or "").strip(), m) for m in data)


def on_feed(feed: Dict[str, Dict[str, Any]], row) -> Optional[Dict[str, Any]]:
    # either shape: a row parked just before the fixed tag shipped was sent
    # without it
    return (feed.get(full_caption(row).strip())
            or feed.get(full_caption(row, brand=False).strip()))


def reconcile(conn, token: str, ig_id: str) -> None:
    """Settle posts left mid-publish, before anything new goes out.

    media_publish is the one call whose outcome we cannot infer from a failure:
    if the reply is lost, the post may or may not be on the account. The row is
    parked as 'publishing' beforehand, and the only source of truth is the feed
    itself — so ask it. A caption is unique per post, which makes it the join.

    Confirmed on the feed  -> published, with the real media id.
    Definitively absent    -> back to the queue, to go out at the next slot.
    Cannot tell            -> stop. Publishing again is how you double-post.
    """
    stuck = store.in_flight(conn)
    if not stuck:
        return
    # The docstring has always promised three outcomes and the code only had
    # two. An empty page is the missing one, and recent_feed raises on it:
    # treating it as "never published" requeues a post that is already live.
    try:
        feed = recent_feed(token, ig_id)
    except GraphError as e:
        raise GraphError("%s — leaving %s parked"
                         % (e, ", ".join(r["id"] for r in stuck)))
    for row in stuck:
        hit = on_feed(feed, row)
        if hit:
            store.mark_published(conn, row["id"], hit["id"], hit.get("permalink"))
            print("reconciled: %s did publish -> %s"
                  % (row["id"], hit.get("permalink") or hit["id"]))
        else:
            store.requeue(conn, row["id"])
            print("reconciled: %s never published — back in the queue" % row["id"])


# -------------------------------------------------------------------- commands
def cmd_check(args: argparse.Namespace) -> int:
    token, ig_id = need("IG_ACCESS_TOKEN"), ig_user()
    ok = True

    try:
        me = get(ig_id, token, fields="id,username,account_type,media_count")
        print("account    @%s (%s, %s posts)" % (
            me.get("username"), me.get("account_type"), me.get("media_count")))
    except GraphError as e:
        print("account    FAILED — %s" % e)
        return 1

    try:
        lim = get("%s/content_publishing_limit" % ig_id, token,
                  fields="quota_usage,config")
        d = (lim.get("data") or [{}])[0]
        quota = d.get("config", {}).get("quota_total", 50)
        print("rate limit %s/%s posts used in the last 24h" % (d.get("quota_usage", 0), quota))
    except GraphError as e:
        print("rate limit unavailable — %s" % e)

    # The single highest-consequence silent failure left in the system: the
    # token lasts 60 days and can only be refreshed while alive. If
    # refresh-token.yml is dropped often enough, everything stops at once and
    # the fix itself stops working. Cheap to ask, so ask on every check.
    days = token_days_left()
    if days is None:
        ok = False
        print("token      issue date unrecorded  <-- CANNOT TELL")
        _alert("Nothing records when the Instagram token was issued, so its "
               "expiry cannot be checked. Run\n"
               "  python3 publish.py refresh-token --write\n"
               "which rotates it and writes content/token_rotated.txt.")
    else:
        print("token      %d days left%s"
              % (days, "  <-- REFRESH IT" if days < 14 else ""))
        if days < 14:
            ok = False
            _alert("The Instagram token expires in %d days, and it can only be "
                   "refreshed while it is still alive. Locally:\n"
                   "  python3 publish.py refresh-token --write\n"
                   "then paste the value it prints into the IG_ACCESS_TOKEN "
                   "repository secret." % days)

    conn = store.connect()
    c = store.counts(conn)
    print("queue      %s" % (", ".join("%s %d" % kv for kv in sorted(c.items())) or "empty"))

    now = local_now()
    w = current_window(now)
    if not w:
        print("window     %s — closed (%s)" % (
            now.strftime("%H:%M"),
            ", ".join("%s %s-%s" % (x["name"], x["after"], x["before"])
                      for x in cfg("publish_windows", []))))
    else:
        print("window     %s — %s is %s" % (
            now.strftime("%H:%M"), w["name"],
            "already used today" if window_used(conn, w, now) else "OPEN"))
    print("format     next ships as a %s" % store.format_for(conn, now))

    nxt = store.next_queued(conn)
    if nxt:
        urls = slide_urls(nxt["id"], len(json.loads(nxt["slides"])))
        missing = [u for u in urls if not url_is_live(u)]
        if missing:
            ok = False
            print("images     NOT LIVE — %d of %d missing:" % (len(missing), len(urls)))
            for u in missing:
                print("             %s" % u)
            print("           GitHub Pages has not deployed these yet. Meta pulls the")
            print("           image itself, so publishing now would fail.")
        else:
            print("images     all %d slides of %s are live" % (len(urls), nxt["id"]))
    return 0 if ok else 1


def cmd_whoami(args: argparse.Namespace) -> int:
    """Resolve IG_USER_ID from a token alone, so you only have to find one value."""
    token = need("IG_ACCESS_TOKEN")
    me = get("me", token, fields="user_id,username,account_type,media_count")
    uid = me.get("user_id") or me.get("id")
    print("username     @%s" % me.get("username"))
    print("account type %s" % me.get("account_type"))
    print("media count  %s" % me.get("media_count"))
    print("\nIG_USER_ID=%s" % uid)
    print("\nAdd that line to .env. ('me' also works in place of the id.)")
    return 0


def cmd_queue(args: argparse.Namespace) -> int:
    with open(args.src) as f:
        blob = json.load(f)
    posts = blob.get("posts") or blob.get("accepted") or []
    if args.ids:
        wanted = set(x.strip() for x in args.ids.split(","))
        posts = [p for p in posts if p.get("id") in wanted]
        unknown = wanted - set(p.get("id") for p in posts)
        if unknown:
            sys.exit("unknown post ids: %s" % ", ".join(sorted(unknown)))
    if not posts:
        sys.exit("nothing to queue")

    conn = store.connect(write=True)
    added = sum(1 for p in posts if store.enqueue(conn, p))
    print("queued %d new, %d already known" % (added, len(posts) - added))
    print("queue now: %s" % store.counts(conn))
    return 0


def cmd_next(args: argparse.Namespace) -> int:
    conn = store.connect(write=True)

    # The window gate comes first, before the mailbox and before any API call:
    # this job now runs 72 times a day and only two of those should do work.
    w = None
    if not (args.now or args.dry_run):
        now = local_now()
        w = current_window(now)
        if not w:
            print("%s — outside the publish windows, nothing to do"
                  % now.strftime("%H:%M"))
            return 0
        if window_used(conn, w, now):
            print("%s — the %s window already published today"
                  % (now.strftime("%H:%M"), w["name"]))
            return 0
        wait = too_soon(conn, now)
        if wait:
            print("%s — %s window open, but only %d min since the last post; "
                  "waiting %d min so they do not compete"
                  % (now.strftime("%H:%M"), w["name"],
                     int(cfg("min_publish_gap_minutes", 90)) - wait, wait))
            return 0
        print("%s — %s window open" % (now.strftime("%H:%M"), w["name"]))

    # Read vetoes immediately before publishing. Actions cannot receive a
    # webhook, but this job runs seconds before the post goes out, so polling
    # here makes the veto window real-time rather than a scheduled sweep.
    done = []
    for uid, ids in notify.fetch_commands():
        for pid in ids:
            print("veto: %s" % ("skipped %s" % pid if store.skip(conn, pid)
                                else "%s was not queued" % pid))
        done.append(uid)
    notify.mark_done(done)      # only after the skips are committed

    token, ig_id = ("", "")
    if not args.dry_run:
        token, ig_id = need("IG_ACCESS_TOKEN"), ig_user()
        # Anything left mid-publish by a dropped connection is settled against
        # the real feed before a single new container is created. It can also
        # put a post back at the head of the queue, so it runs before the pick.
        reconcile(conn, token, ig_id)

    row = store.next_queued(conn, args.id)
    if not row and args.id:
        # Named by a button, so the answer has to be specific: the id is either
        # unknown, already out, or vetoed, and "nothing to publish" would read
        # as an empty queue.
        cur = conn.execute("SELECT status FROM posts WHERE id=?",
                           (args.id,)).fetchone()
        print("%s is %s — only a queued post can be published"
              % (args.id, cur["status"] if cur else "not a post in the queue"))
        return 1
    if not row:
        # An empty queue at any other moment is fine. An empty queue while a
        # window is OPEN is a missed slot, and it is the only way this system
        # silently falls behind — so say it loudly and put it where it will be
        # seen rather than buried in the log of one poll out of seventy-two.
        if w:
            _alert("Nothing to publish and the %s window is open (%s-%s IST).\n"
                   "A slot will be missed unless generate refills the queue "
                   "before %s." % (w["name"], w["after"], w["before"],
                                   w["before"]))
        else:
            print("queue is empty")
        return 0

    slides = json.loads(row["slides"])
    urls = slide_urls(row["id"], len(slides))
    caption = full_caption(row)
    fmt = args.format or store.format_for(conn, datetime.now(timezone.utc))

    print("%s — %s, %d slides" % (row["id"], fmt, len(slides)))
    for u in urls:
        print("  %s" % u)
    if fmt == "reel":
        print("  %s" % reel_url(row["id"]))
    print("caption: %s" % caption)

    if args.dry_run:
        print("\n--dry-run: nothing sent.")
        return 0

    missing = [u for u in urls if not url_is_live(u)]
    if missing:
        store.mark_failed(conn, row["id"], "images not reachable: %s" % missing[0])
        sys.exit("images are not publicly reachable yet — run `check` for detail")

    if fmt == "reel" and not (url_is_live(reel_url(row["id"]))
                              and url_is_live(cover_url(row["id"]))):
        # This used to ship the carousel instead. Carousels are gone, and a
        # carousel in a reel slot is the format that reached a third as far.
        # Leave the row queued: assets.yml backfills the reel every two hours
        # and the next poll inside a window publishes it.
        _alert("%s is due but its reel or cover is not on the release yet. "
               "Not publishing; it stays queued for the next poll." % row["id"])
        sys.exit("reel asset is not on the release yet — not publishing")
    store.set_format(conn, row["id"], fmt)

    # The last word on "is this already out?" is the feed, not posts.db.
    # From 1 to 10 Dec 2026 nine reels went out twice: a run published, its
    # state commit failed, and the next run read a posts.db that never heard
    # of it. posts.db travels by git and git can fail; the feed cannot lie.
    # Cannot tell -> stop, the same rule reconcile follows.
    try:
        live = on_feed(recent_feed(token, ig_id), row)
    except GraphError as e:
        sys.exit("not publishing %s: %s" % (row["id"], e))
    if live:
        store.mark_published(conn, row["id"], live["id"], live.get("permalink"))
        print("%s is already on the feed (%s) — recorded it, posted nothing"
              % (row["id"], live.get("permalink") or live["id"]))
        return 0

    try:
        if fmt == "reel":
            r = post("%s/media" % ig_id, token, media_type="REELS",
                     video_url=reel_url(row["id"]), caption=caption,
                     cover_url=cover_url(row["id"]), share_to_feed="true")
            print("  reel container %s" % r["id"], end=" ", flush=True)
            # Meta transcodes the video, which takes far longer than pulling a
            # handful of PNGs. 180s is not enough for a reel.
            wait_for_container(r["id"], token, "reel", timeout=420, interval=8)
            print("FINISHED")
            parent = r
        else:
            parent = None

        children = []
        for n, u in enumerate(urls if parent is None else [], 1):
            # alt_text has been accepted on image and carousel-item containers
            # since March 2025. Not on reels, which is why the reel branch
            # above does not send it.
            r = post("%s/media" % ig_id, token, image_url=u,
                     is_carousel_item="true",
                     alt_text=alt_text_for(row, slides[n - 1], n, len(slides)))
            children.append(r["id"])
            print("  container %s" % r["id"], end=" ", flush=True)
            wait_for_container(r["id"], token, "slide")
            print("FINISHED")

        if parent is None:
            parent = post("%s/media" % ig_id, token, media_type="CAROUSEL",
                          children=",".join(children), caption=caption)
            print("  carousel  %s" % parent["id"], end=" ", flush=True)
            wait_for_container(parent["id"], token, "carousel")
            print("FINISHED")

        # The point of no return: past this line a lost reply is ambiguous, so
        # the row is parked as 'publishing' and the next run reconciles it.
        store.mark_publishing(conn, row["id"], parent["id"])
        pub = post("%s/media_publish" % ig_id, token, creation_id=parent["id"])
        media_id = pub["id"]

        permalink = None
        try:
            permalink = get(media_id, token, fields="permalink").get("permalink")
        except GraphError:
            pass

        store.mark_published(conn, row["id"], media_id, permalink)
        print("\npublished %s -> %s" % (row["id"], permalink or media_id))
        return 0
    except GraphError as e:
        if store.in_flight(conn):
            # media_publish was already sent. Whether it landed is unknown, so
            # this row stays parked rather than being retried blindly.
            sys.exit("publish failed after media_publish: %s\n"
                     "%s is held as 'publishing' — the next run checks the feed\n"
                     "and either records it or puts it back in the queue." % (e, row["id"]))
        store.mark_failed(conn, row["id"], str(e))
        sys.exit("publish failed: %s" % e)


def cmd_skip(args: argparse.Namespace) -> int:
    conn = store.connect(write=True)
    for pid in args.ids:
        print("skipped %s" % pid if store.skip(conn, pid)
              else "%s was not queued — nothing to skip" % pid)
    print("queue now: %s" % store.counts(conn))
    return 0


def cmd_unskip(args: argparse.Namespace) -> int:
    conn = store.connect(write=True)
    for pid in args.ids:
        print("%s is back in the queue" % pid if store.unskip(conn, pid)
              else "%s was not skipped — nothing to put back" % pid)
    print("queue now: %s" % store.counts(conn))
    return 0


def cmd_queue_list(args: argparse.Namespace) -> int:
    conn = store.connect()
    rows = store.queued(conn)
    if not rows:
        print("queue is empty")
        return 0
    for r in rows:
        print("%-6s %s" % (r["id"], json.loads(r["slides"])[0][:70]))
    return 0


def cmd_insights(args: argparse.Namespace) -> int:
    token = need("IG_ACCESS_TOKEN")
    conn = store.connect(write=True)
    rows = store.published(conn)
    if not rows:
        print("nothing published yet")
        return 0

    # Newest first, and only the window where numbers still move. This runs on
    # every publish; without a bound it is one API call per post ever made,
    # three times a day, growing forever — 200 sequential calls on a job that
    # is meant to take a minute.
    rows = rows[:int(args.limit)]
    for row in rows:
        mid = row["ig_media_id"]
        try:
            res = get("%s/insights" % mid, token, metric=",".join(MEDIA_METRICS))
        except GraphError as e:
            print("%-6s insights unavailable — %s" % (row["id"], e))
            continue
        vals = {}
        for item in res.get("data", []):
            series = item.get("values") or [{}]
            vals[item["name"]] = series[0].get("value")

        # Watch time, in a second call, only for reels. A separate call rather
        # than a longer metric list because the two cannot be mixed, and a
        # failure here must not cost the numbers already in hand — reels are
        # ~95% of output now, so this is the measurement that matters most and
        # it is also the one most likely to change under us.
        if (row["format"] or "carousel") == "reel":
            try:
                wr = get("%s/insights" % mid, token,
                         metric=",".join(REEL_METRICS))
                for item in wr.get("data", []):
                    col = WATCH_COLUMN.get(item["name"])
                    if col:
                        vals[col] = (item.get("values") or [{}])[0].get("value")
            except GraphError as e:
                print("%-6s watch time unavailable — %s" % (row["id"], e))

        store.record_metrics(conn, mid, row["id"], vals)

        reach = vals.get("reach") or 0
        rate = lambda k: ("%.2f%%" % (100.0 * (vals.get(k) or 0) / reach)) if reach else "-"
        watch = vals.get("avg_watch_ms")
        print("%-6s reach %-7s shares %-5s (%s)  saves %-5s (%s)  likes %-4s%s"
              % (row["id"], reach, vals.get("shares"), rate("shares"),
                 vals.get("saved"), rate("saved"), vals.get("likes"),
                 "" if watch is None else "  watched %.1fs" % (watch / 1000.0)))
    # Followers, once per pull: the one account-level number that says whether
    # any of the above is turning into an audience. Best-effort — a failure
    # here must not cost the per-post numbers already recorded.
    try:
        me = get("me", token, fields="followers_count,follows_count,media_count")
        store.record_account(conn, me)
        print("\naccount: %s followers, %s posts" % (me.get("followers_count"),
                                                    me.get("media_count")))
    except GraphError as e:
        print("\naccount numbers unavailable — %s" % e)
    print("\nShares/reach and saves/reach are the primary metrics; per-post")
    print("profile_views was deprecated in Graph API v21.")
    return 0


def cmd_posts(args: argparse.Namespace) -> int:
    """Every published post with its numbers, for working out why one travelled.

    This used to be a bar per post on the Pages dashboard. By post forty that
    is a column nobody can read, and it was answering a question the page is
    not for: the page says whether the account is working, this says which
    post did what and alongside which choices.

    Sorted by reach so the outliers are at the ends, which is where the
    learning is — g036 reached 154 and g044 reached 3, and the difference is
    not in the format column.
    """
    conn = store.connect()
    rows = [r for r in store.published_with_metrics(conn) if r["published_at"]]
    if not rows:
        print("nothing published yet")
        return 0
    rows.sort(key=lambda r: -(r["reach"] or 0))
    if args.format:
        rows = [r for r in rows if (r["format"] or "carousel") == args.format]

    print("%-6s %-8s %-10s %6s %6s %6s %5s %5s  %-8s %s"
          % ("id", "format", "published", "reach", "views", "watch",
             "likes", "sends", "target", "move"))
    for r in rows:
        w = r["avg_watch_ms"]
        print("%-6s %-8s %-10s %6s %6s %6s %5s %5s  %-8s %s"
              % (r["id"], (r["format"] or "?")[:8], r["published_at"][:10],
                 r["reach"] or 0, r["views"] or 0,
                 "%.1fs" % (w / 1000.0) if w else "\u2014",
                 r["likes"] or 0, r["shares"] or 0,
                 (r["target"] or "\u2014")[:8], (r["move"] or "\u2014")[:26]))
    print("\n%d posts. Watch time is reels only, and is per play rather than"
          % len(rows))
    print("per person \u2014 see `ab` for why it is not a target.")
    return 0


def cmd_styles(args: argparse.Namespace) -> int:
    """Reel style vs reel style since 2026-11-26. Arithmetic in metrics.by_style."""
    r = metrics.by_style(store.connect())
    names = list(metrics.STYLES)

    def f(v, fmt):
        return "-" if v is None else fmt % v
    print("%-22s" % "day-one, reels" + "".join("%10s" % n for n in names))
    for label, key, fmt in (("posts", "n", "%d"), ("median reach", "reach", "%.0f"),
                            ("median watch (s)", "watch_s", "%.1f"),
                            ("shares per 1k reach", "shares_per_1k", "%.1f"),
                            ("likes per 1k reach", "likes_per_1k", "%.0f")):
        print("%-22s" % label + "".join("%10s" % f(r[n][key], fmt) for n in names))
    low = min(v["n"] for v in r.values())
    if low < 10:
        print("\nToo early: the smallest arm has %d posts. Read this at 30 each." % low)
    return 0


def cmd_phases(args: argparse.Namespace) -> int:
    """v1 (the 70-day test) against v2 (since relaunch_date). metrics.phases."""
    ph = metrics.phases(store.connect())
    a, b = ph["v1"], ph["v2"]

    def f(v, fmt):
        return "-" if v is None else fmt % v
    print("%-30s %16s %16s" % ("", "v1 (test)", "v2 (since %s)" % ph["split"][5:]))
    for label, key, fmt in (("posts", "posts", "%d"), ("days", "days", "%d"),
                            ("posts per day", "per_day", "%.1f"),
                            ("median first-day reach", "day1_median", "%.0f"),
                            ("average first-day reach", "day1_mean", "%.1f"),
                            ("median watch (s)", "watch_median", "%.1f"),
                            ("shares per 1k reached", "shares_per_1k", "%.1f"),
                            ("likes per 1k reached", "likes_per_1k", "%.0f"),
                            ("shares per post", "shares_per_post", "%.2f"),
                            ("saves per post", "saves_per_post", "%.2f"),
                            ("reach, lifetime", "reach", "%d"),
                            ("views, lifetime", "views", "%d")):
        print("%-30s %16s %16s" % (label, f(a[key], fmt), f(b[key], fmt)))
    fol = ph["followers"]
    print("%-30s %16s %16s" % ("followers", "not tracked",
                               fol["last"][1] if fol["last"] else "-"))
    print("\nv1 ran %s to %s, then %d days with nothing posted."
          % (a["start"].strftime("%d %b") if a["start"] else "-",
             a["end"].strftime("%d %b"), ph["gap_days"]))
    if b["with_day_one"] < 10:
        print("Too early for v2: %d post(s) have a first-day number. Read at ~30."
              % b["with_day_one"])
    return 0


def cmd_ab(args: argparse.Namespace) -> int:
    """Carousel versus reel, printed. The arithmetic lives in metrics.py."""
    r = metrics.compare(store.connect())

    print("%-18s %10s %10s %10s" % ("", "carousel", "reel", "ratio"))
    print("%-18s %10d %10d" % ("posts", r["n"]["carousel"], r["n"]["reel"]))
    for line in r["lines"]:
        fmt = (lambda v: "-" if v is None else
               ("%.2f%%" % (v * 100) if line["pct"] else "%.0f" % v))
        print("%-18s %10s %10s %10s"
              % (line["label"], fmt(line["carousel"]), fmt(line["reel"]),
                 "%.1fx" % line["ratio"] if line["ratio"] else "\u2014"))

    print()
    print(r["verdict"])
    if r["caveat"]:
        print(r["caveat"])
    print("\nShares per reach is the tiebreaker: reach says Instagram showed it")
    print("to more people, shares says they passed it on. Only the second one")
    print("compounds. Reel watch time is not in the comparison because")
    print("carousels cannot report it — only metrics both formats produce.")

    w = metrics.watch(store.connect())
    if w["n"]:
        print("\nReel watch time, %d reels: mean %.1fs, median %.1fs"
              % (w["n"], w["mean"], w["median"]))
        if w["corr_reach"] is not None:
            print("Correlation with reach: %+.2f." % w["corr_reach"], end=" ")
            if w["corr_reach"] < 0:
                print("NEGATIVE — the reels watched longest\n"
                      "reached fewest. avg_watch_time is per play, so a cold\n"
                      "non-follower audience drags it down; a low number here\n"
                      "can mean wide distribution. Do not optimise it yet.")
            else:
                print("")
    return 0


TOKEN_LIFE_DAYS = 60
TOKEN_MARK = os.path.join(ROOT, "content", "token_rotated.txt")


def token_rotated_on() -> Optional[datetime]:
    """When the token now in use was issued, as recorded by --write."""
    try:
        with open(TOKEN_MARK) as f:
            return datetime.fromisoformat(f.read().strip()).replace(
                tzinfo=timezone.utc)
    except (IOError, ValueError):
        return None


def stamp_token_rotated() -> None:
    with open(TOKEN_MARK, "w") as f:
        f.write(datetime.now(timezone.utc).date().isoformat() + "\n")


def token_days_left() -> Optional[int]:
    """Days until the long-lived token expires, from the recorded issue date.

    This used to call refresh_access_token and return its expires_in, on the
    reasoning that refreshing is idempotent and reading the expiry is the
    useful half. It is not idempotent: the call mints a NEW token string and
    reports the lifetime of THAT, so the reading described a token which was
    then discarded and `check` printed about sixty days every single time it
    ran. The "REFRESH IT" alarm at fourteen days could never fire, which is
    the one job the number had.

    It also meant every publish run minted a token nobody installed.

    So: no network, and the answer comes from the date the live token was
    actually put in place. None means nothing has recorded one, which is
    itself worth shouting about.
    """
    when = token_rotated_on()
    if when is None:
        return None
    age = (datetime.now(timezone.utc) - when).days
    return TOKEN_LIFE_DAYS - age


def cmd_refresh_token(args: argparse.Namespace) -> int:
    """Long-lived tokens last 60 days and can only be refreshed while still alive."""
    token = need("IG_ACCESS_TOKEN")
    res = _request("GET", "%s/refresh_access_token" % GRAPH,
                   {"grant_type": "ig_refresh_token", "access_token": token})
    new, expires = res.get("access_token"), res.get("expires_in", 0)
    if args.quiet:                      # for scripting: the token and nothing else
        print(new)
        return 0
    print("new token valid for %d days" % (expires // 86400))
    if args.write:
        path = os.path.join(ROOT, ".env")
        lines, seen = [], False
        if os.path.exists(path):
            with open(path) as f:
                for line in f:
                    if line.startswith("IG_ACCESS_TOKEN="):
                        lines.append("IG_ACCESS_TOKEN=%s\n" % new)
                        seen = True
                    else:
                        lines.append(line)
        if not seen:
            lines.append("IG_ACCESS_TOKEN=%s\n" % new)
        with open(path, "w") as f:
            f.writelines(lines)
        stamp_token_rotated()
        print("written to .env, and content/token_rotated.txt stamped %s"
              % datetime.now(timezone.utc).date().isoformat())
        print("\nNow paste this into the IG_ACCESS_TOKEN repository secret, or")
        print("CI keeps using the old one and the stamp will be a lie:")
        print("  https://github.com/%s/settings/secrets/actions"
              % cfg("repo", "rajat5ranjan/30unfortunately"))
    else:
        print("\n%s\n\nStore this. Re-run with --write to update .env, or update the\n"
              "IG_ACCESS_TOKEN repository secret." % new)
    return 0


def main() -> None:
    envfile.load()
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check").set_defaults(fn=cmd_check)
    sub.add_parser("whoami").set_defaults(fn=cmd_whoami)

    q = sub.add_parser("queue")
    q.add_argument("--src", default=os.path.join(ROOT, "content", "seed_posts.json"))
    q.add_argument("--ids", help="comma-separated post ids; omit for all")
    q.set_defaults(fn=cmd_queue)

    n = sub.add_parser("next")
    n.add_argument("--dry-run", action="store_true")
    n.add_argument("--format", choices=("carousel", "reel"),
                   help="override the day's format; the A/B assumes you do not")
    n.add_argument("--now", action="store_true",
                   help="ignore the publish windows and go")
    n.add_argument("--id", help="publish this queued post instead of the head")
    n.set_defaults(fn=cmd_next)

    sub.add_parser("due").set_defaults(fn=cmd_due)
    wt = sub.add_parser("wait")
    wt.add_argument("--max", type=int, default=330,
                    help="minutes ahead of a window worth sleeping for")
    wt.set_defaults(fn=cmd_wait)
    sub.add_parser("ab").set_defaults(fn=cmd_ab)
    sub.add_parser("styles").set_defaults(fn=cmd_styles)
    sub.add_parser("phases").set_defaults(fn=cmd_phases)

    ps = sub.add_parser("posts")
    ps.add_argument("--format", choices=("reel", "carousel"),
                    help="only one arm")
    ps.set_defaults(fn=cmd_posts)

    ins = sub.add_parser("insights")
    ins.add_argument("--limit", type=int, default=25,
                     help="how many of the most recent posts to refresh")
    ins.set_defaults(fn=cmd_insights)
    sub.add_parser("list").set_defaults(fn=cmd_queue_list)

    sk = sub.add_parser("skip")
    sk.add_argument("ids", nargs="+", help="post ids to remove from the queue")
    sk.set_defaults(fn=cmd_skip)

    us = sub.add_parser("unskip")
    us.add_argument("ids", nargs="+", help="post ids to put back in the queue")
    us.set_defaults(fn=cmd_unskip)

    r = sub.add_parser("refresh-token")
    r.add_argument("--write", action="store_true", help="update .env in place")
    r.add_argument("--quiet", action="store_true", help="print only the token")
    r.set_defaults(fn=cmd_refresh_token)

    args = ap.parse_args()
    try:
        sys.exit(args.fn(args))
    except GraphError as e:
        sys.exit("Instagram API error: %s" % e)


if __name__ == "__main__":
    main()
