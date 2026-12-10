#!/usr/bin/env python3
"""
tests.py — the publish path, exercised without touching the network.

    python3 tests.py

stdlib only, so it runs in the publish job, which installs nothing.

It exists because of one bug. `from datetime import time` shadowed the stdlib
`time` module that wait_for_container polls with, and nothing caught it:
publish.py imported, compiled and passed `check` — the failure only appeared
against a live container, after a post had already been half-created. Anything
reached only when a real publish is in flight needs a stub and a test.
"""
import json
import os
import sys
import io
import re
import sqlite3
import xml.etree.ElementTree as ET
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools"))

import audio
import command
import control
import dash
import metrics
import publish
import store
import trend_agent


class ImportsAreNotShadowed(unittest.TestCase):
    def test_time_is_the_stdlib_module(self):
        import time as stdlib_time
        self.assertIs(publish.time, stdlib_time,
                      "publish.time is not the stdlib module — something in an "
                      "import list shadowed it")
        self.assertIsInstance(publish.time.time(), float)


class WaitForContainer(unittest.TestCase):
    """The path that only runs while a post is half-created."""

    def _stub(self, statuses):
        seq = list(statuses)
        def fake_get(cid, token, **kw):
            return {"status_code": seq.pop(0) if seq else "FINISHED"}
        return fake_get

    def test_returns_once_finished(self):
        publish.get = self._stub(["IN_PROGRESS", "IN_PROGRESS", "FINISHED"])
        publish.wait_for_container("1", "t", "slide", timeout=30, interval=0)

    def test_raises_on_error_status(self):
        publish.get = self._stub(["ERROR"])
        with self.assertRaises(publish.GraphError):
            publish.wait_for_container("1", "t", "slide", timeout=30, interval=0)

    def test_times_out_rather_than_hanging(self):
        publish.get = self._stub(["IN_PROGRESS"] * 100)
        with self.assertRaises(publish.GraphError):
            publish.wait_for_container("1", "t", "reel", timeout=0, interval=0)


class Windows(unittest.TestCase):
    """Read from config.json rather than hardcoded, because the deadlines moved
    once already and a test that restates them only proves it was edited twice.
    What is asserted is the shape: no overlap, and a boundary that is inclusive
    at the start and exclusive at the end."""

    def windows(self):
        return publish.cfg("publish_windows", [])

    def test_every_window_opens_and_closes_where_config_says(self):
        day = "2026-09-18 "
        for w in self.windows():
            for t, expected in ((w["after"], w["name"]), (w["before"], None)):
                now = datetime.strptime(day + t, "%Y-%m-%d %H:%M")
                got = publish.current_window(now)
                self.assertEqual(got["name"] if got else None, expected,
                                 "%s at %s" % (w["name"], t))

    def test_a_minute_before_opening_is_still_closed(self):
        for w in self.windows():
            h, m = map(int, w["after"].split(":"))
            now = datetime(2026, 9, 18, h, m) - timedelta(minutes=1)
            self.assertIsNone(publish.current_window(now), w["name"])

    def test_windows_do_not_overlap(self):
        spans = sorted((w["after"], w["before"], w["name"]) for w in self.windows())
        for (a1, b1, n1), (a2, _, n2) in zip(spans, spans[1:]):
            self.assertLess(a1, b1, n1)
            self.assertLessEqual(b1, a2, "%s overruns into %s" % (n1, n2))


class Waiting(unittest.TestCase):
    """GitHub delivers two or three scheduled runs a day per workflow here, so
    a run that lands hours before a window has to sleep into it rather than
    hope another one lands inside it."""

    def wins(self):
        return sorted(publish.cfg("publish_windows", []), key=lambda w: w["after"])

    def at(self, hhmm, minutes=0):
        h, m = map(int, hhmm.split(":"))
        return datetime(2026, 11, 30, h, m) + timedelta(minutes=minutes)

    def run_with(self, now, used=(), max_minutes=330):
        real = publish.window_used
        publish.window_used = lambda conn, w, n=None: w["name"] in used
        try:
            return publish.next_wait(None, now, max_minutes)
        finally:
            publish.window_used = real

    def test_inside_an_unused_window_goes_now(self):
        w = self.wins()[0]
        secs, got = self.run_with(self.at(w["after"], 10))
        self.assertEqual((secs, got["name"]), (0.0, w["name"]))

    def test_before_a_window_sleeps_until_it_opens(self):
        w = self.wins()[0]
        secs, got = self.run_with(self.at(w["after"], -200))
        self.assertEqual((secs, got["name"]), (200 * 60.0, w["name"]))

    def test_too_far_ahead_does_not_sleep(self):
        w = self.wins()[0]
        self.assertIsNone(self.run_with(self.at(w["after"], -331)))

    def test_a_used_window_is_skipped_for_the_next_one(self):
        first, second = self.wins()[:2]
        got = self.run_with(self.at(second["after"], -60), used=(first["name"],))
        self.assertEqual(got[1]["name"], second["name"])
        # inside the used first window, the second is too far away to wait for
        # unless it is within max — either way it never returns the used one
        got = self.run_with(self.at(first["after"], 5), used=(first["name"],),
                            max_minutes=24 * 60)
        self.assertEqual(got[1]["name"], second["name"])

    def test_after_the_last_window_nothing_is_due(self):
        last = self.wins()[-1]
        self.assertIsNone(self.run_with(self.at(last["before"], 5)))

    def test_schedule_for_the_page(self):
        first, second = self.wins()[:2]
        real = publish.window_post
        publish.window_post = lambda conn, w, n=None: "g900" if w["name"] == first["name"] else None
        try:
            now = self.at(first["before"], 30)
            states = [(w["name"], w["state"], w["post"])
                      for w in publish.todays_windows(None, now)]
            self.assertEqual(states[0], (first["name"], "posted", "g900"))
            self.assertEqual(states[1][1], "later")
            slots = publish.upcoming_slots(None, 3, now)
            self.assertEqual([(d.date() - now.date()).days for d, _ in slots], [0, 1, 1])
            self.assertEqual([w["name"] for _, w in slots],
                             [second["name"], first["name"], second["name"]])
        finally:
            publish.window_post = real

    def test_two_windows_a_day(self):
        self.assertEqual(len(self.wins()), 2)


class Spacing(unittest.TestCase):
    """The widened deadlines put one window's end within an hour of the next
    window's start. Without this guard a single sparse afternoon could put two
    posts out 50 minutes apart, competing for the same audience."""

    class FakeConn(object):
        def __init__(self, rows):
            self.rows = rows

    def since(self, minutes_ago, now=None):
        now = now or datetime(2026, 9, 18, 20, 0)
        # published_at is stored in UTC; local_now() is UTC + the offset, so the
        # fixture has to be written in UTC or the guard reads hours off.
        off = timedelta(minutes=int(publish.cfg("publish_utc_offset_minutes", 330)))
        at = (now - timedelta(minutes=minutes_ago)) - off
        rows = [{"published_at": at.isoformat(timespec="seconds")}]
        real = store.published
        store.published = lambda conn: rows
        try:
            return publish.too_soon(None, now)
        finally:
            store.published = real

    def test_blocks_a_post_that_is_too_close_to_the_last_one(self):
        gap = int(publish.cfg("min_publish_gap_minutes", 90))
        self.assertEqual(self.since(gap - 30), 30)
        self.assertEqual(self.since(1), gap - 1)

    def test_allows_one_once_the_gap_has_passed(self):
        gap = int(publish.cfg("min_publish_gap_minutes", 90))
        self.assertEqual(self.since(gap), 0)
        self.assertEqual(self.since(gap + 600), 0)

    def test_an_empty_history_never_blocks(self):
        real = store.published
        store.published = lambda conn: []
        try:
            self.assertEqual(publish.too_soon(None), 0)
        finally:
            store.published = real


class Formats(unittest.TestCase):
    """Reels only, since 2026-11-26. Carousels lost 21-21 and then 25-67."""

    def _conn(self, last_carousel):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(store.SCHEMA)
        for _col, add, _back in store.MIGRATIONS:
            conn.execute(add)
        if last_carousel:
            conn.execute(
                "INSERT INTO posts (id, slides, caption, status, format,"
                " published_at) VALUES ('x','[]','c','published','carousel',?)",
                (last_carousel,))
        return conn

    def test_no_carousel_however_long_since_the_last(self):
        now = datetime(2026, 11, 26, tzinfo=timezone.utc)
        for gap in (0, 7, 40):
            last = (now - timedelta(days=gap)).isoformat()
            self.assertEqual(store.format_for(self._conn(last), now), "reel")

    def test_an_empty_history_is_a_reel_too(self):
        now = datetime(2026, 11, 26, tzinfo=timezone.utc)
        self.assertEqual(store.format_for(self._conn(None), now), "reel")

    def test_a_naive_now_does_not_crash_the_status_command(self):
        """publish.py check works in local wall-clock time and passes it in."""
        stored = datetime(2026, 10, 1, tzinfo=timezone.utc).isoformat()
        self.assertEqual(store.format_for(self._conn(stored), datetime(2026, 11, 26)),
                         "reel")

    def test_urls(self):
        self.assertTrue(publish.reel_url("g005").endswith("/reels/g005.mp4"))
        self.assertEqual(len(publish.slide_urls("g005", 3)), 3)


class Reconcile(unittest.TestCase):
    """The only place in the system that can double-post.

    A row parked as 'publishing' means media_publish was sent and the reply was
    lost. reconcile() decides from the live feed whether it landed. Getting
    "absent" wrong publishes it twice.
    """

    class Conn(object):
        """Enough of a connection for reconcile: it only reaches the DB through
        the store functions, which are stubbed."""

    def run_with(self, feed_data, media_count, stuck=("g001",), keywords=None):
        rows = [{"id": i, "caption": "cap-%s" % i,
                 "keywords": json.dumps(keywords) if keywords else None}
                for i in stuck]
        calls = {"published": [], "requeued": []}
        real = (store.in_flight, store.mark_published, store.requeue, publish.get)
        store.in_flight = lambda conn: rows
        store.mark_published = lambda c, i, m, p: calls["published"].append(i)
        store.requeue = lambda c, i: calls["requeued"].append(i)

        def fake_get(path, token, **kw):
            if "media_count" in kw.get("fields", ""):
                return {"media_count": media_count}
            return {"data": feed_data}

        publish.get = fake_get
        try:
            publish.reconcile(self.Conn(), "tok", "me")
        finally:
            (store.in_flight, store.mark_published,
             store.requeue, publish.get) = real
        return calls

    def test_a_post_found_on_the_feed_is_recorded(self):
        c = self.run_with([{"id": "17", "caption": "cap-g001",
                            "permalink": "http://x"}], 9)
        self.assertEqual(c["published"], ["g001"])
        self.assertEqual(c["requeued"], [])

    def test_it_matches_the_caption_instagram_actually_received(self):
        """The hashtag line is part of the published caption, so it is part
        of the string reconcile has to search for. Get this wrong and a post
        that DID publish reads as absent, and absent means publish it again."""
        live = "cap-g001\n\n#rent #gym #thirties"
        c = self.run_with([{"id": "17", "caption": live, "permalink": "http://x"}],
                          9, keywords=["rent", "gym", "thirties"])
        self.assertEqual(c["published"], ["g001"])
        self.assertEqual(c["requeued"], [])

    def test_a_post_captioned_before_the_brand_tag_still_matches(self):
        live = "cap-g001\n\n#rent #gym #thirties"
        c = self.run_with([{"id": "17", "caption": live, "permalink": "http://x"}],
                          9, keywords=["rent", "gym", "thirties"])
        self.assertEqual(c["published"], ["g001"])
        live = "cap-g001\n\n#rent #gym #being30"
        c = self.run_with([{"id": "17", "caption": live, "permalink": "http://x"}],
                          9, keywords=["rent", "gym", "thirties"])
        self.assertEqual(c["published"], ["g001"])

    def test_a_post_queued_before_keywords_existed_still_matches(self):
        c = self.run_with([{"id": "17", "caption": "cap-g001",
                            "permalink": "http://x"}], 9, keywords=None)
        self.assertEqual(c["published"], ["g001"])

    def test_a_post_genuinely_absent_goes_back_in_the_queue(self):
        c = self.run_with([{"id": "17", "caption": "something else"}], 9)
        self.assertEqual(c["requeued"], ["g001"])
        self.assertEqual(c["published"], [])

    def test_an_empty_feed_from_a_non_empty_account_refuses_to_guess(self):
        # The failure this guards: the API answers with an empty page, every
        # parked row looks absent, and a post that is already live is requeued
        # and published a second time.
        with self.assertRaises(publish.GraphError):
            self.run_with([], 9)

    def test_an_empty_feed_from_an_empty_account_is_believed(self):
        c = self.run_with([], 0)
        self.assertEqual(c["requeued"], ["g001"])


class NoDoublePost(unittest.TestCase):
    """1-10 Dec 2026: nine reels went out twice. A run published, its state
    push failed, and the next run read a posts.db that had never heard of the
    post. The feed is checked right before posting, whatever posts.db says."""

    ROW = {"id": "g140", "caption": "cap-g140", "keywords": None,
           "slides": json.dumps(["a", "b"])}

    def run_next(self, feed_data, media_count=9):
        calls = {"posted": [], "published": []}
        stubs = {
            (store, "connect"): lambda write=False: object(),
            (store, "next_queued"): lambda conn, pid=None: self.ROW,
            (store, "in_flight"): lambda conn: [],
            (store, "format_for"): lambda conn, now: "reel",
            (store, "set_format"): lambda conn, pid, fmt: None,
            (store, "mark_published"): lambda c, i, m, p: calls["published"].append((i, m)),
            (store, "mark_publishing"): lambda c, i, m: None,
            (publish.notify, "fetch_commands"): lambda: [],
            (publish.notify, "mark_done"): lambda done: None,
            (publish, "need"): lambda name: "tok",
            (publish, "ig_user"): lambda: "me",
            (publish, "url_is_live"): lambda u: True,
            (publish, "post"): lambda path, token, **kw: calls["posted"].append(path) or {"id": "c1"},
            (publish, "wait_for_container"): lambda *a, **kw: None,
            (publish, "get"): lambda path, token, **kw: (
                {"media_count": media_count} if "media_count" in kw.get("fields", "")
                else {"data": feed_data}),
        }
        real = {k: getattr(*k) for k in stubs}
        for (mod, name), fn in stubs.items():
            setattr(mod, name, fn)
        args = publish.argparse.Namespace(now=True, dry_run=False, id=None, format=None)
        try:
            rc = publish.cmd_next(args)
        except SystemExit as e:
            rc = e
        finally:
            for (mod, name), fn in real.items():
                setattr(mod, name, fn)
        return rc, calls

    def test_a_post_already_on_the_feed_is_recorded_not_posted_again(self):
        live = publish.full_caption(self.ROW)
        rc, calls = self.run_next([{"id": "999", "caption": live, "permalink": "http://x"}])
        self.assertEqual(rc, 0)
        self.assertEqual(calls["posted"], [])
        self.assertEqual(calls["published"], [("g140", "999")])

    def test_a_post_not_on_the_feed_goes_out(self):
        rc, calls = self.run_next([{"id": "998", "caption": "some other post"}])
        self.assertEqual(rc, 0)
        self.assertIn("me/media_publish", calls["posted"])

    def test_an_unreadable_feed_posts_nothing(self):
        rc, calls = self.run_next([], media_count=120)
        self.assertIsInstance(rc, SystemExit)
        self.assertEqual(calls["posted"], [])

    def test_the_publish_jobs_check_out_main_not_the_trigger_commit(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, ".github", "workflows", "publish.yml")) as f:
            wf = f.read()
        self.assertEqual(wf.count("uses: actions/checkout@v4"),
                         wf.count("uses: actions/checkout@v4\n        with:\n          ref: main"))



class Discoverability(unittest.TestCase):
    def _row(self, caption, keywords):
        return {"caption": caption,
                "keywords": json.dumps(keywords) if keywords is not None else None}

    def test_the_visible_caption_is_untouched_without_keywords(self):
        row = self._row("Whose mother is this?", None)
        self.assertEqual(publish.full_caption(row), "Whose mother is this?\n\n#being30")
        self.assertEqual(publish.full_caption(row, brand=False), "Whose mother is this?")

    def test_the_brand_tag_comes_last_after_two_of_the_post_own(self):
        out = publish.full_caption(self._row("x", ["rent", "gym", "emi"]))
        self.assertEqual(out.split("\n")[-1], "#rent #gym #being30")

    def test_the_brand_tag_is_not_repeated_when_a_keyword_is_the_same(self):
        out = publish.full_caption(self._row("x", ["being 30", "rent", "gym"]))
        self.assertEqual(out.split("\n")[-1], "#rent #gym #being30")

    def test_tags_go_on_their_own_line_never_into_the_joke(self):
        out = publish.full_caption(self._row("Whose mother is this?",
                                             ["co-living bangalore", "rent", "gym"]))
        first = out.split("\n")[0]
        self.assertEqual(first, "Whose mother is this?")
        self.assertIn("#colivingbangalore", out)
        self.assertNotIn("#", first)

    def test_at_most_three_tags_and_no_duplicates(self):
        out = publish.full_caption(self._row("x", ["rent", "rent", "gym", "emi"]))
        self.assertEqual(out.count("#"), 3)
        old = publish.full_caption(self._row("x", ["rent", "rent", "gym", "emi"]), brand=False)
        self.assertEqual(old.split("\n")[-1], "#rent #gym #emi")

    def test_alt_text_carries_the_slide_text_verbatim(self):
        alt = publish.alt_text_for(self._row("x", ["rent"]),
                                   "Same mattress.\nThe phone costs more.", 2, 3)
        self.assertIn("Same mattress. The phone costs more.", alt)
        self.assertIn("Slide 2 of 3", alt)
        self.assertIn("rent", alt)

    def test_alt_text_stays_under_the_api_limit(self):
        alt = publish.alt_text_for(self._row("x", ["rent"]), "w " * 900, 1, 3)
        self.assertLessEqual(len(alt), 1000)


# render.py needs Pillow and publish.yml installs nothing, same reason as
# brain.py above.
try:
    import render as _render
except Exception:                      # pragma: no cover - depends on the job
    _render = None


@unittest.skipIf(_render is None, "render.py needs Pillow; publish.yml has none")
class ContactSheet(unittest.TestCase):
    """The sheet is the approval UI, so it lists what can still be acted on."""

    SHEET = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "docs", "index.html")

    def setUp(self):
        """write_contact_sheet writes the real page. Put it back afterwards,
        or running the tests silently replaces the live site with fixtures."""
        with io.open(self.SHEET, encoding="utf-8") as f:
            self._saved = f.read()

    def tearDown(self):
        with io.open(self.SHEET, "w", encoding="utf-8") as f:
            f.write(self._saved)

    def _sheet(self, status):
        real_all, real_status, real_dash = (
            _render.all_known_posts, _render.queue_status, _render.dashboard)
        _render.all_known_posts = lambda: [
            {"id": i, "slides": ["a", "b"]} for i in sorted(status)]
        _render.queue_status = lambda: dict(
            (k, v) for k, v in status.items() if v)
        _render.dashboard = lambda: {}
        try:
            _render.write_contact_sheet([], "@x")
            with io.open(self.SHEET, encoding="utf-8") as f:
                return f.read()
        finally:
            _render.all_known_posts = real_all
            _render.queue_status = real_status
            _render.dashboard = real_dash

    def test_a_published_post_is_not_listed(self):
        html = self._sheet({"g001": "published", "g002": "queued"})
        self.assertIn("reels/g002.mp4", html)
        self.assertNotIn("reels/g001.mp4", html)

    def test_a_skipped_post_is_not_listed(self):
        html = self._sheet({"g001": "skipped", "g002": "queued"})
        self.assertNotIn("reels/g001.mp4", html)

    def test_a_seed_with_no_database_row_is_not_pending(self):
        """p002-p012 have no row and never will; unknown is not queued."""
        html = self._sheet({"p002": None, "g002": "queued"})
        self.assertNotIn("media/p002/", html)
        self.assertIn("reels/g002.mp4", html)

    def test_an_empty_queue_says_so_rather_than_listing_everything(self):
        """The fallback used to be 'or everything', which dumped all 71."""
        html = self._sheet({"g001": "published", "g002": "skipped"})
        self.assertIn("Nothing is waiting", html)
        self.assertNotIn("reels/g001.mp4", html)

    def test_it_says_how_many_it_is_not_showing(self):
        html = self._sheet({"g001": "published", "g002": "skipped",
                            "g003": "queued"})
        self.assertIn("2 already published", html)


class TargetSpelling(unittest.TestCase):
    """One spelling per target: the self cap divides by these counts."""

    def test_the_two_spellings_of_the_wellness_industry_collapse(self):
        self.assertEqual(store.normalise_target("the_wellness_industry"),
                         store.normalise_target("wellness industry"))

    def test_case_does_not_make_a_second_target(self):
        self.assertEqual(store.normalise_target("LinkedIn"), "linkedin")

    def test_a_leading_the_is_dropped(self):
        self.assertEqual(store.normalise_target("the wedding industry"),
                         "wedding industry")

    def test_the_is_only_dropped_as_a_word(self):
        """A target that merely starts with those letters keeps them."""
        self.assertEqual(store.normalise_target("theatre"), "theatre")

    def test_runs_of_whitespace_collapse(self):
        self.assertEqual(store.normalise_target("  society   uncle "),
                         "society uncle")

    def test_nothing_stays_nothing(self):
        """enqueue turns an empty target into 'self'; it must not become 'the'."""
        self.assertEqual(store.normalise_target(None), "")
        self.assertEqual(store.normalise_target("   "), "")

    def test_a_target_the_brand_file_never_listed_is_still_allowed(self):
        """Normalising is not a whitelist."""
        self.assertEqual(store.normalise_target("Dog Walker"), "dog walker")


class Charts(unittest.TestCase):
    """The dashboard is best-effort: render.py swallows any exception here and
    ships a sheet with no numbers, so a crash is silent. These are the inputs
    that would cause one."""

    CUM = [{"id": "g001", "at": "2026-09-17T14:40:00+00:00", "reach": 21,
            "views": 47},
           {"id": "g011", "at": "2026-09-20T15:59:00+00:00", "reach": 151,
            "views": 182},
           {"id": "g036", "at": "2026-09-28T05:15:00+00:00", "reach": 305,
            "views": 353}]

    ROWS = [{"id": "g001", "format": "carousel", "reach": 21, "views": 47,
             "shares": 1, "likes": 4, "published_at": "2026-09-17T14:40:00+00:00"},
            {"id": "g011", "format": "reel", "reach": 130, "views": 135,
             "shares": 0, "likes": 3, "published_at": "2026-09-20T15:59:00+00:00"},
            {"id": "g036", "format": "reel", "reach": 154, "views": 171,
             "shares": 0, "likes": 4, "published_at": "2026-09-28T05:15:00+00:00"}]

    def test_the_svg_is_well_formed(self):
        for svg in re.findall(r'<svg.*?</svg>',
                              dash.totals_over_time(self.CUM), re.S):
            ET.fromstring(svg)

    def test_both_series_are_drawn(self):
        self.assertEqual(dash.totals_over_time(self.CUM).count("<polyline"), 2)

    def test_every_point_lands_inside_the_viewbox(self):
        svg = dash.totals_over_time(self.CUM, w=760, h=190)
        for pts in re.findall(r'class="ln [^"]*" points="(.*?)"', svg):
            for pair in pts.split():
                x, y = [float(v) for v in pair.split(",")]
                self.assertTrue(0 <= x <= 760, x)
                self.assertTrue(0 <= y <= 190, y)

    def test_both_series_carry_a_visible_label(self):
        """The palette check flags both against this background, which makes
        direct labels an obligation rather than a nicety."""
        svg = dash.totals_over_time(self.CUM)
        self.assertEqual(svg.count('class="dlab'), 2)
        self.assertIn("reach", svg)
        self.assertIn("views", svg)

    def test_the_label_never_runs_off_the_right_edge(self):
        svg = dash.totals_over_time(self.CUM, w=760, h=190)
        for x in re.findall(r'class="dlab [^"]*" x="([\d.]+)"', svg):
            self.assertLessEqual(float(x), 760 - 50)

    def test_hover_targets_grow_when_points_are_sparse(self):
        """Without JS there is no nearest-point layer, so the hit circle is
        half the gap between points — capped, or a four-post account gets
        saucers."""
        wide = re.findall(r'class="hit [^"]*"[^>]*r="([\d.]+)"',
                          dash.totals_over_time(self.CUM))
        self.assertTrue(wide)
        self.assertLessEqual(float(wide[0]), 12.0)
        self.assertGreaterEqual(float(wide[0]), 6.0)

    def test_one_point_is_not_a_line(self):
        """len(cum) - 1 is the x denominator."""
        self.assertIn("yet", dash.totals_over_time(self.CUM[:1]))

    def test_no_posts_says_so_rather_than_raising(self):
        self.assertIn("yet", dash.totals_over_time([]))
        self.assertEqual(dash.weekly_bars([]), "")

    def test_all_zero_does_not_divide_by_zero(self):
        flat = [dict(c, reach=0, views=0) for c in self.CUM]
        self.assertIn("<svg", dash.totals_over_time(flat))
        self.assertIn("weeks", dash.weekly_bars(
            [dict(r, reach=0) for r in self.ROWS]))

    def test_the_axis_top_is_a_round_number(self):
        self.assertEqual(dash._nice(1497), 2000)
        self.assertEqual(dash._nice(991), 1000)
        self.assertEqual(dash._nice(3), 10)
        self.assertEqual(dash._nice(0), 10)

    def test_a_week_with_only_one_format_still_renders(self):
        self.assertIn("none", dash.weekly_bars(self.ROWS))

    def test_the_page_never_gets_a_script_tag(self):
        """Hover is a <title> per point precisely because there is no JS."""
        self.assertNotIn("<script", dash.totals_over_time(self.CUM))
        self.assertNotIn("<script", dash.weekly_bars(self.ROWS))
        self.assertIn("<title>", dash.totals_over_time(self.CUM))

    def test_day_one_is_day_one_not_day_zero(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(store.SCHEMA)
        for _c, add, _b in store.MIGRATIONS + store.METRIC_MIGRATIONS:
            conn.execute(add)
        now = datetime.now(timezone.utc)
        conn.execute(
            "INSERT INTO posts (id, slides, caption, status, published_at)"
            " VALUES ('g001','[]','','published',?)", (now.isoformat(),))
        self.assertEqual(metrics.running(conn)["days"], 1)

    def test_an_account_that_has_published_nothing_has_no_start_date(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(store.SCHEMA)
        for _c, add, _b in store.MIGRATIONS + store.METRIC_MIGRATIONS:
            conn.execute(add)
        self.assertIsNone(metrics.running(conn)["since"])


class TrendSelection(unittest.TestCase):
    """Eight trends were picked from 160 candidates and two were usable."""

    def test_a_foreign_story_is_dropped(self):
        self.assertIsNotNone(trend_agent.blocked(
            "East London landlord failed to address fire safety, fined GBP 30,000"))

    def test_a_press_release_is_dropped(self):
        self.assertIn("press release", trend_agent.blocked(
            "Signature Water Takes Festival-Goers Closer to Nature at Ziro Festival"))

    def test_celebrity_fluff_is_dropped(self):
        self.assertIn("fluff", trend_agent.blocked(
            "Ronit Roy, 60, stuns fans with six-pack abs and a chest workout"))

    def test_booked_is_as_blocked_as_arrested(self):
        """Indian outlets write 'booked'; the arrest and court terms missed it."""
        self.assertIsNotNone(trend_agent.blocked(
            "Bengaluru Zomato manager booked for telling staff to learn Hindi"))

    def test_a_headline_with_no_india_marker_is_dropped(self):
        self.assertEqual(trend_agent.blocked(
            "Usha Vance nearly falls aircraft stairs holding newborn"),
            "no India marker")

    def test_rs_does_not_match_inside_stairs(self):
        """The bug that let the line above through: "rs " in "stai(rs h)olding".

        Every short marker had it - pg, sip, nit, lic.
        """
        self.assertFalse(trend_agent.about_india("stairs holding newborn"))
        self.assertFalse(trend_agent.about_india("gossip about the upgrade"))
        self.assertTrue(trend_agent.about_india("Water bottles for Rs 265 each"))

    def test_the_stories_worth_keeping_survive(self):
        for t in ("RBI repo rate hike to raise home loan EMIs",
                  "Gurugram woman spends over 50% salary on rent",
                  "Festive hiring grows 7% to 1.27 lakh jobs, led by quick commerce",
                  "All On Rent: Water bottles for Rs 265 each, Rs 2.3 Lakh for ACs",
                  "Karnataka liquor volumes flat in H1 as beer gets three cheers"):
            self.assertIsNone(trend_agent.blocked(t), t)

    def test_a_rupee_symbol_counts_though_it_is_not_a_word(self):
        self.assertTrue(trend_agent.about_india("Rent is now ₹48,000 a month"))


class TokenExpiry(unittest.TestCase):
    """The gauge used to call refresh, report the lifetime of the token it
    minted, and throw that token away — so it read ~60 days forever and the
    alarm at 14 days could never fire."""

    def setUp(self):
        self.real = publish.TOKEN_MARK
        self.tmp = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                ".token_mark_test")
        publish.TOKEN_MARK = self.tmp

    def tearDown(self):
        publish.TOKEN_MARK = self.real
        if os.path.exists(self.tmp):
            os.remove(self.tmp)

    def _stamp(self, days_ago):
        when = (datetime.now(timezone.utc) - timedelta(days=days_ago)).date()
        with open(self.tmp, "w") as f:
            f.write(when.isoformat() + "\n")

    def test_it_counts_down_from_the_recorded_date(self):
        self._stamp(20)
        self.assertEqual(publish.token_days_left(), 40)

    def test_a_fresh_token_has_its_whole_life(self):
        self._stamp(0)
        self.assertEqual(publish.token_days_left(), publish.TOKEN_LIFE_DAYS)

    def test_an_expired_token_goes_negative_rather_than_clamping(self):
        """Clamping at zero would read the same as 'expires today'."""
        self._stamp(70)
        self.assertEqual(publish.token_days_left(), -10)

    def test_the_alarm_can_actually_fire(self):
        """The whole point: at 13 days the number is under the threshold."""
        self._stamp(publish.TOKEN_LIFE_DAYS - 13)
        self.assertLess(publish.token_days_left(), 14)

    def test_no_record_is_not_silently_healthy(self):
        self.assertIsNone(publish.token_days_left())

    def test_an_unparseable_record_is_not_silently_healthy(self):
        with open(self.tmp, "w") as f:
            f.write("whenever\n")
        self.assertIsNone(publish.token_days_left())

    def test_the_committed_marker_is_readable(self):
        """The real file, since CI reads it and a typo there is silent."""
        publish.TOKEN_MARK = self.real
        self.assertIsInstance(publish.token_days_left(), int)


# brain.py needs PyYAML and google-genai, and publish.yml runs this file with
# no pip install at all — that is why tests.py is stdlib-only. So these skip
# where the dependency is absent rather than dragging it into the publish job.
try:
    import brain as _brain
except Exception:                      # pragma: no cover - depends on the job
    _brain = None


@unittest.skipIf(_brain is None, "brain.py needs PyYAML; publish.yml has none")
class LandingShape(unittest.TestCase):
    """84% of the first 58 posts ended on the same two-line couplet."""

    def test_the_shape_the_old_rule_asked_for_is_recognised(self):
        self.assertTrue(_brain.is_couplet(
            ["hook", "middle", "You are thirty-three.\n\nYou are buying a "
                               "drawing of a building."]))

    def test_one_sentence_is_not_a_couplet(self):
        self.assertFalse(_brain.is_couplet(
            ["hook", "middle", "You are now shaped like the problem."]))

    def test_three_beats_are_not_a_couplet(self):
        self.assertFalse(_brain.is_couplet(
            ["hook", "middle", "Nobody called.\n\nNobody wrote.\n\nGone."]))

    def test_a_long_second_line_is_not_a_couplet(self):
        """The couplet is about balance; a run-on second line reads as speech."""
        self.assertFalse(_brain.is_couplet(
            ["hook", "middle", "You are thirty-three.\n\nSomewhere in a server "
             "in Hyderabad there is a field with your name in it that nobody "
             "has looked at since March."]))

    def test_an_empty_post_does_not_crash_the_ranker(self):
        self.assertFalse(_brain.is_couplet([]))
        self.assertFalse(_brain.is_couplet([""]))


class Phases(unittest.TestCase):
    """v1 vs v2 split on relaunch_date, first-day numbers per side."""

    def setUp(self):
        import metrics
        self.m = metrics
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        import store as st
        self.conn.executescript(st.SCHEMA)
        have = set(r["name"] for r in self.conn.execute("PRAGMA table_info(posts)"))
        for col, add, _ in st.MIGRATIONS:
            if col not in have:
                self.conn.execute(add)
        have = set(r["name"] for r in self.conn.execute("PRAGMA table_info(metrics)"))
        for col, add, _ in getattr(st, "METRIC_MIGRATIONS", []):
            if col not in have:
                self.conn.execute(add)

    def add(self, pid, pub, reach, shares=0, fmt="reel"):
        self.conn.execute("INSERT INTO posts (id, slides, caption, status, published_at, "
                          "ig_media_id, format) VALUES (?, '[]', '', 'published', ?, ?, ?)",
                          (pid, pub, "m" + pid, fmt))
        cap = (datetime.fromisoformat(pub) + timedelta(hours=20)).isoformat()
        self.conn.execute("INSERT INTO metrics (ig_media_id, post_id, captured_at, reach, "
                          "views, likes, shares, saved) VALUES (?,?,?,?,?,?,?,0)",
                          ("m" + pid, pid, cap, reach, reach, 1, shares))

    def test_split_and_medians(self):
        self.add("g001", "2026-09-17T08:00:00+00:00", 10, fmt="carousel")
        self.add("g002", "2026-09-18T08:00:00+00:00", 30)
        self.add("g003", "2026-11-01T08:00:00+00:00", 20, shares=1)
        self.add("g114", "2026-11-26T08:00:00+00:00", 50, shares=2)
        ph = self.m.phases(self.conn, split="2026-11-26")
        self.assertEqual(ph["v1"]["posts"], 3)
        self.assertEqual(ph["v2"]["posts"], 1)
        self.assertEqual(ph["v1"]["day1_median"], 20)
        self.assertEqual(ph["v2"]["day1_median"], 50)
        self.assertEqual(ph["v1"]["carousels"], 1)
        self.assertEqual(ph["gap_days"], 24)
        self.assertEqual(ph["v2"]["shares"], 2)

    def test_nothing_published(self):
        ph = self.m.phases(self.conn, split="2026-11-26")
        self.assertEqual(ph["v1"]["posts"], 0)
        self.assertIsNone(ph["v2"]["day1_median"])


@unittest.skipIf(_brain is None, "brain.py needs PyYAML; publish.yml has none")
class StyleChooser(unittest.TestCase):
    """The judge scores how well each shape fits; code picks, nudged by the mix."""

    CFG = {"reel_styles": {"chat": 2, "tweet": 2, "notify": 2, "comments": 2, "card": 1}}

    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp()

    def approved(self, *styles):
        for i, st in enumerate(styles, 1):
            with open(os.path.join(self.dir, "g%03d.json" % i), "w") as f:
                json.dump({"posts": [{"id": "g%03d" % i, "style": st}]}, f)

    def post(self, fit, *shapes):
        p = {"slides": ["a", "b"], "style_fit": fit}
        for sh in shapes:
            p[sh] = {"x": 1}
        return p

    def pick(self, post):
        return _brain.pick_style(post, self.CFG, approved_dir=self.dir)

    def test_a_clearly_better_shape_wins_even_when_it_is_ahead(self):
        self.approved("notify", "notify", "notify")
        self.assertEqual(self.pick(self.post({"notify": 5, "chat": 3}, "notify", "chat")),
                         "notify")

    def test_near_equals_go_to_the_style_the_mix_is_short_of(self):
        self.approved("chat", "chat", "chat", "tweet")
        self.assertEqual(self.pick(self.post({"chat": 4, "comments": 4}, "chat", "comments")),
                         "comments")

    def test_a_forced_shape_is_never_used(self):
        self.assertEqual(self.pick(self.post({"chat": 2, "card": 3}, "chat")), "card")

    def test_no_judge_scores_falls_back_to_rotation(self):
        self.approved("tweet", "chat")
        self.assertIn(self.pick(self.post({}, "tweet", "chat", "notify")), ("notify",))

    def test_only_the_card_without_renditions(self):
        self.assertEqual(self.pick(self.post({"chat": 5})), "card")

    def test_a_zero_weight_retires_a_style(self):
        cfg = {"reel_styles": {"chat": 0, "card": 1}}
        self.assertEqual(_brain.pick_style(self.post({"chat": 5}, "chat"), cfg,
                                           approved_dir=self.dir), "card")


@unittest.skipIf(_brain is None, "brain.py needs PyYAML; publish.yml has none")
class NewRenditionsAreVetted(unittest.TestCase):
    def setUp(self):
        self.brand = _brain.load_brand()

    def test_the_contract_examples_pass(self):
        R = self.brand["renditions"]
        p = {"notify": json.loads(json.dumps(R["notify"]["example"])),
             "comments": json.loads(json.dumps(R["comments"]["example"]))}
        self.assertEqual(_brain.vet_renditions(p, self.brand), [])
        self.assertIn("notify", p)
        self.assertIn("comments", p)

    def test_too_few_notifications_is_dropped(self):
        p = {"notify": {"items": [{"app": "bank", "title": "Salary", "text": "Rs 1"}]}}
        notes = _brain.vet_renditions(p, self.brand)
        self.assertNotIn("notify", p)
        self.assertTrue(notes and notes[0].startswith("notify dropped"))

    def test_an_unknown_app_becomes_messages(self):
        items = [{"app": "WhatsApp", "title": "Mummy", "text": "Beta khana kha liya?"}] * 3
        p = {"notify": {"items": [dict(i) for i in items]}}
        _brain.vet_renditions(p, self.brand)
        self.assertEqual(p["notify"]["items"][0]["app"], "messages")

    def test_a_long_comment_is_dropped(self):
        p = {"comments": {"source": "Office Updates", "post": "WFO from Monday.",
                          "items": [{"user": "a", "text": "ok"}, {"user": "b", "text": "ok"},
                                    {"user": "c", "text": "x " * 80}]}}
        _brain.vet_renditions(p, self.brand)
        self.assertNotIn("comments", p)


@unittest.skipIf(_brain is None, "brain.py needs PyYAML; publish.yml has none")
class ShortReels(unittest.TestCase):
    """People leave a reel at ~4s, so the whole reel has a character budget."""
    def setUp(self):
        self.brand = _brain.load_brand()

    def test_a_chat_inside_every_line_limit_but_over_budget_is_dropped(self):
        msgs = [{"from": "them" if i % 2 else "me", "text": "x" * 60} for i in range(5)]
        p = {"chat": {"title": "Papa", "messages": msgs}}
        notes = _brain.vet_renditions(p, self.brand)
        self.assertNotIn("chat", p)
        self.assertTrue(any("characters on screen" in n for n in notes))

    def test_voice_notes_and_names_are_not_counted(self):
        p = {"chat": {"title": "A very long contact name indeed",
                      "messages": [{"from": "me", "text": "abc"},
                                   {"from": "them", "kind": "voice", "text": "x" * 99}]}}
        self.assertEqual(_brain.shown_chars(p, "chat"), 3)

    def test_the_short_examples_fit_their_own_budget(self):
        budget = self.brand["renditions"]["max_shown_chars"]
        with open(_brain.SHORT_EXAMPLES) as f:
            posts = json.load(f)["posts"]
        self.assertTrue(posts)
        for p in posts:
            self.assertLessEqual(_brain.shown_chars(p, "card"),
                                 self.brand["slides"]["max_chars_total"], p["id"])
            self.assertLessEqual(_brain.shown_chars(p, p["style"]), budget[p["style"]], p["id"])

    def test_the_short_examples_are_shown_first(self):
        with open(_brain.SHORT_EXAMPLES) as f:
            first = json.load(f)["posts"][0]["slides"][0]
        prompt = _brain.build_system_prompt(self.brand, _brain.load_history(),
                                            {"few_shot_count": 8,
                                             "structure_enforce_from": 20})
        examples = prompt.split("APPROVED EXAMPLES", 1)[1]
        self.assertLess(examples.index(first), examples.index("==="))


@unittest.skipIf(_brain is None, "brain.py needs PyYAML; publish.yml has none")
class NewFormatsRender(unittest.TestCase):
    """The samples build: frames, a score with an outro, a full-size cover."""

    def test_samples_build(self):
        try:
            import formats
        except Exception as e:                # pragma: no cover
            self.skipTest("formats need Pillow: %s" % e)
        for name in ("notify", "comments"):
            frames, sc, cover = formats.get(name).build(formats.sample(name),
                                                         "@30unfortunately", 6)
            self.assertEqual(cover.size, (1080, 1920))
            self.assertGreater(sc["outro"]["start"], 5.0)
            self.assertAlmostEqual(len(frames) / 6.0, sc["duration"], places=1)


@unittest.skipIf(_brain is None, "brain.py needs PyYAML; publish.yml has none")
class KeywordsCanBeRankedIn(unittest.TestCase):
    """A keyword becomes a hashtag, and #yoga is a lottery with 12 followers."""

    def setUp(self):
        self.brand = _brain.load_brand()

    def test_two_word_terms_pass(self):
        self.assertEqual(_brain.gate_keywords(
            {"keywords": ["bengaluru rent", "rent deposit", "sharma ji"]},
            self.brand), [])

    def test_a_one_word_term_is_refused(self):
        fails = _brain.gate_keywords(
            {"keywords": ["yoga", "posture fix", "back pain"]}, self.brand)
        self.assertTrue(fails and "yoga" in fails[0])

    def test_a_hyphen_counts_as_two_words(self):
        self.assertEqual(_brain.gate_keywords(
            {"keywords": ["co-living", "flat rent", "broker scam"]},
            self.brand), [])

    def test_a_banned_head_term_is_refused_even_at_two_words(self):
        fails = _brain.gate_keywords(
            {"keywords": ["artificial intelligence", "flat rent", "broker scam"]},
            self.brand)
        self.assertTrue(fails and "artificial intelligence" in fails[0])

    def test_a_post_predating_the_field_is_left_alone(self):
        self.assertEqual(_brain.gate_keywords({}, self.brand), [])


class IssueCommands(unittest.TestCase):
    """The issue title is the only input to this system that arrives as free
    text from outside a script, and command.yml interpolates the argument into
    a shell line afterwards. The owner check in the workflow is access control;
    this is the escaping."""

    def test_the_buttons_produce_commands_that_parse(self):
        for kind, expect in (("queued", ("now", "skip")),
                             ("skipped", ("unskip",)),
                             (None, ("approve",))):
            html = control.bar("g006", kind, rank=3)
            titles = [t.replace("%20", " ") for t in
                      __import__("re").findall(r"issues/new\?title=([^&]+)", html)]
            self.assertEqual(len(titles), len(expect), kind)
            for title, verb in zip(titles, expect):
                go, got, _ = command.parse(title)
                self.assertEqual((go, got), ("ok", verb), title)

    def test_a_published_post_gets_no_buttons(self):
        self.assertNotIn("issues/new", control.bar("g001", "published"))

    def test_junk_arguments_never_reach_the_shell(self):
        for title in ("now g006; rm -rf /", "skip $(whoami)", "skip g6",
                      "approve twelve", "approve 0", "skip ../../etc"):
            go, _, _ = command.parse(title)
            self.assertEqual(go, "bad", title)

    def test_a_real_issue_is_left_alone(self):
        for title in ("Reel audio is broken", "", "skipping the gym"):
            self.assertEqual(command.parse(title)[0], "ignore", title)


class Numbers(unittest.TestCase):
    """The arithmetic behind `ab` and the dashboard, on a throwaway DB.

    Both readings come from metrics.py now, so a test here covers the page and
    the terminal at once. The fixture is deliberately lopsided: one arm with a
    single huge post is exactly the shape that makes a mean lie and a median
    hold.
    """

    def _db(self, rows, base=None):
        """rows: (format, reach, views, shares, age_hours_at_capture).

        age_hours is how old the post was when the capture was taken, because
        that is the whole question day_one answers: a post measured at three
        hours and one measured at three days are not comparable numbers.
        """
        import sqlite3
        base = base or datetime(2026, 9, 1, tzinfo=timezone.utc)
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(store.SCHEMA)
        # Both migration lists, rather than hand-adding the one column this
        # fixture needs: every reader goes through published_with_metrics, so a
        # column added to the real DB and not here fails nine tests at once
        # with a bare "no such column".
        for _col, add, _back in store.MIGRATIONS + store.METRIC_MIGRATIONS:
            conn.execute(add)
        for i, row in enumerate(rows):
            fmt, reach, views, shares = row[:4]
            age = row[4] if len(row) > 4 else 20
            mid, pid = "m%d" % i, "x%03d" % i
            pub = base + timedelta(days=i)
            conn.execute(
                "INSERT INTO posts (id, slides, caption, status, format,"
                " published_at, ig_media_id) VALUES (?,'[]','',?,?,?,?)",
                (pid, "published", fmt, pub.isoformat(), mid))
            conn.execute(
                "INSERT INTO metrics (ig_media_id, post_id, captured_at, reach,"
                " views, shares) VALUES (?,?,?,?,?,?)",
                (mid, pid, (pub + timedelta(hours=age)).isoformat(), reach,
                 views, shares))
        conn.commit()
        return conn

    def test_only_the_newest_capture_counts(self):
        """Metrics rows are cumulative, so summing the history triples reach."""
        conn = self._db([("carousel", 10, 20, 1)])
        conn.execute("INSERT INTO metrics (ig_media_id, post_id, captured_at,"
                     " reach, views, shares) VALUES ('m0','x000',"
                     "'2026-09-05T06:00:00+00:00', 30, 60, 3)")
        conn.commit()
        o = metrics.overview(conn)
        self.assertEqual((o["reach"], o["views"], o["posts"]), (30, 60, 1))

    def test_a_post_too_young_to_judge_is_left_out(self):
        """Reach accrues for days; a three-hour-old post is not a data point."""
        conn = self._db([("carousel", 40, 80, 2, 20), ("reel", 3, 5, 0, 3)])
        self.assertEqual([r["id"] for r in metrics.day_one(conn)], ["x000"])

    def test_day_one_reads_the_last_capture_before_24h(self):
        """Not the newest capture — the newest one taken inside the window."""
        conn = self._db([("carousel", 10, 20, 0, 18)])
        conn.execute("INSERT INTO metrics (ig_media_id, post_id, captured_at,"
                     " reach, views, shares) VALUES ('m0','x000',"
                     "'2026-09-09T00:00:00+00:00', 999, 999, 9)")
        conn.commit()
        self.assertEqual(metrics.day_one(conn)[0]["reach"], 10)
        self.assertEqual(metrics.overview(conn)["reach"], 999)

    def test_a_naive_timestamp_does_not_crash_the_page(self):
        conn = self._db([("carousel", 10, 20, 0, 18)])
        conn.execute("UPDATE metrics SET captured_at='2026-09-01T18:00:00'")
        conn.commit()
        self.assertEqual(len(metrics.day_one(conn)), 1)

    def test_a_median_is_not_moved_by_one_outlier(self):
        conn = self._db([("carousel", 10, 1, 0), ("carousel", 12, 1, 0),
                         ("carousel", 900, 1, 0)])
        line = metrics.compare(conn)["lines"][0]
        self.assertEqual(line["carousel"], 12)

    def test_an_empty_arm_never_divides_by_zero(self):
        cmp_ = metrics.compare(self._db([("carousel", 10, 20, 0)]))
        self.assertEqual(cmp_["n"], {"carousel": 1, "reel": 0})
        self.assertIsNone(cmp_["ci"])
        self.assertTrue(all(l["ratio"] is None for l in cmp_["lines"][:2]))
        self.assertIn("Not enough posts", cmp_["headline"])

    def test_a_tiny_sample_always_carries_its_caveat(self):
        conn = self._db([("carousel", 10, 20, 0)] * 4 + [("reel", 90, 99, 2)] * 3)
        cmp_ = metrics.compare(conn)
        self.assertIsNotNone(cmp_["ci"])
        self.assertIn("Reels reach", cmp_["headline"])
        self.assertIsNotNone(cmp_["caveat"],
                             "3 posts in an arm must never read as a result")

    def test_the_dashboard_survives_an_empty_database(self):
        """It is best-effort on the sheet, but it should not need to be."""
        html = dash.block(self._db([]))
        self.assertIn("median first-day reach", html)
        self.assertIn("total reach", html)
        self.assertIn("total views", html)
        self.assertIn("Metrics have never been pulled", dash.v2_block(self._db([])))
        self.assertNotIn("smaller arm", html)
        # The two charts have to degrade to a sentence, not an empty <svg>.
        self.assertIn("Not enough published posts", html)
        self.assertNotIn("<polyline", html)

    def test_stale_metrics_say_so(self):
        conn = self._db([("carousel", 10, 20, 0)])
        conn.execute("UPDATE metrics SET captured_at = ?",
                     ((datetime.now(timezone.utc)
                       - timedelta(hours=dash.STALE_HOURS + 2)).isoformat(),))
        conn.commit()
        self.assertIn("Older than it should be", dash.v2_block(conn))
        conn.execute("UPDATE metrics SET captured_at = ?",
                     (datetime.now(timezone.utc).isoformat(),))
        conn.commit()
        self.assertNotIn("Older than it should be", dash.v2_block(conn))


class Soundtrack(unittest.TestCase):
    """audio.py is stdlib-only on purpose, so the publish job can test it.

    None of this is about taste. It is about the four things that are audible
    as faults rather than as choices: clipping, a click, a seam on the loop,
    and a level that never moves.
    """

    def score(self, slides=3, dur=5.0, keys=70, type_dur=2.0):
        segs, t = [], 0.0
        for n in range(slides):
            segs.append({"role": "hook" if n == 0 else "list",
                         "start": t, "dur": dur, "keys": keys,
                         "type_dur": 0.0 if n == 0 else type_dur,
                         "charge0": 1.0 - n / float(slides),
                         "charge1": 1.0 - (n + 1) / float(slides)})
            t += dur
        return {"slides": segs, "outro": {"start": t, "dur": 3.5},
                "loop": 0.5, "duration": t + 4.0}

    def pcm(self, **kw):
        import array
        a = array.array("h")
        a.frombytes(audio.render(self.score(**kw)))
        return a

    def test_length_matches_the_plan(self):
        sc = self.score()
        a = self.pcm()
        self.assertAlmostEqual(len(a) / float(audio.SR), sc["duration"], delta=0.02)

    def test_nothing_clips(self):
        a = self.pcm()
        self.assertLessEqual(max(abs(v) for v in a), int(32767 * audio.PEAK) + 2,
                             "the limiter let something past PEAK")

    def test_no_step_big_enough_to_click(self):
        """A click is a discontinuity. One sample's worth of the highest
        partial in the mix at full level is the steepest a real waveform can
        be; anything above it is a join that was never faded. TOP_HZ rather
        than a number here, so changing the material cannot quietly widen the
        thing this test is guarding."""
        a = self.pcm()
        step = max(abs(a[i + 1] - a[i]) for i in range(len(a) - 1))
        ceiling = 32767 * audio.PEAK * 2 * 3.14159 * audio.TOP_HZ / audio.SR
        self.assertLess(step, ceiling, "a sample step too big to be a waveform")

    def test_the_loop_has_no_seam(self):
        """Both ends silent and equal, or the replay clicks — and replays are
        most of a reel's watch time."""
        a = self.pcm()
        self.assertEqual(list(a[:3]), [0, 0, 0])
        self.assertEqual(list(a[-3:]), [0, 0, 0])

    def test_the_typing_leads(self):
        """Keys on top, melody underneath. A reel where the tune leads is a
        reel whose soundtrack is about nothing, which is how three earlier
        versions of this file went wrong — so it is worth a test rather
        than a comment.

        Slide 1 does not type and slide 2 does, so the same file gives both
        measurements and normalisation cannot flatter either of them.
        """
        import math
        a = self.pcm()
        sc = self.score()
        quiet, loud = sc["slides"][0], sc["slides"][1]

        def rms(t0, t1):
            seg = a[int(t0 * audio.SR):int(t1 * audio.SR)]
            return math.sqrt(sum(v * v for v in seg) / max(1, len(seg)))

        melody = rms(quiet["start"] + 0.8, quiet["start"] + quiet["dur"])
        typing = rms(loud["start"], loud["start"] + loud["type_dur"])
        self.assertGreater(typing / melody, 1.6,
                           "the melody is competing with the typing")

    def test_it_is_not_monotone(self):
        """The brief was smooth, not flat. Half-second RMS has to move."""
        import math
        a = self.pcm()
        b = audio.SR // 2
        rms = [math.sqrt(sum(v * v for v in a[i:i + b]) / b)
               for i in range(0, len(a) - b, b)]
        self.assertGreater(max(rms) / max(1.0, min(rms)), 2.0,
                           "the level never moves — that is a drone")

    def test_an_empty_plan_is_survivable(self):
        """No slides, no crash: ensure_reels hands this whatever is queued."""
        pcm = audio.render({"slides": [], "outro": {"start": 0.0, "dur": 1.0},
                            "loop": 0.0, "duration": 1.0})
        self.assertEqual(len(pcm), 2 * audio.SR)


if __name__ == "__main__":
    unittest.main(verbosity=2)
