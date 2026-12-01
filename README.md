# Thirty Unfortunately

An autonomous Instagram content agent. Two posts a day — reels — satirising Indian adulthood, generated from live trends,
rendered locally, published via the official Meta API.

**Account:** [@30unfortunately](https://instagram.com/30unfortunately) ·
**Budget:** ₹0/month · **Status:** Phase 3 of 8

## The hypothesis

The original question — *"can an AI content system build an organic Instagram
audience?"* — is not falsifiable with n=1 and no control. It is split into three:

| | Hypothesis | Resolves |
|---|---|---|
| **H1** | The pipeline ships ≥2 publishable posts/day for 90 days on <5 min/day of human time, ₹0 infra | ~90 days, fully in our control |
| **H2** | In a blind test, AI posts are indistinguishable from hand-written ones | ~2 weeks, independent of Instagram |
| **H3** | Share rate ≥1% of reach; N followers by day 90 | ~90 days, noisy, may return null |

H1 and H2 are the real experiment. H3 is the lottery. The design assumes a null
H3 must still leave a usable result.

## Why not single images

Instagram 2026 organic reach: Reels ~30.8%, carousels ~14.5%, **single images
~13.1%** — and single-image reach fell ~22% YoY. Testing a content system using
the platform's worst-performing format confounds the experiment: a null result
would measure the format, not the content. So the account started on carousels
and A/B'd reels against them.

That A/B is finished and reels won by more than the published figures suggest:
**5.0x** the reach, 90% interval 2.0x-6.2x. See **Carousel or reel**.

## Layout

```
brand.yaml              the content contract — identity, voice, gates. The product.
brain.py                trends → prompt → LLM → gates → candidates
render.py               posts → 1080×1350 PNGs + contact sheet
reel.py                 the same posts → 1080×1920 H.264, animated
formats/                one folder per reel type: card, tweet, chat (+ retired carousel)
publish.py              queue → containers → publish → insights
store.py                SQLite: the queue and the metrics history
config.json             model, thresholds, font, Pages base URL
posts.db                committed on purpose — see .gitignore
content/
  seed_posts.json       12 approved posts, the few-shot source
  trends.json           trend input (manual until Phase 5)
  candidates/           generated, committed — two runners have to see them
docs/                   GitHub Pages root — index.html is the approval sheet,
                        media/<id>/N.png is what Meta pulls at publish time
assets/brand/           battery mark, end-mark, profile picture
build/reels/            rendered MP4s, gitignored — they live on a Release
tools/commit_state.sh   commit + push the state, surviving a racing push
tools/release_upload.py puts a reel on a GitHub Release and returns its URL
tools/ensure_reels.py   backfills any queued post whose reel is not on the Release
fonts/                  Bricolage Grotesque (OFL)
tools/                  make_mark_svg.py, make_pfp.py — regenerate brand assets
                        from the card font, so they cannot drift from the cards
```

## Run

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

.venv/bin/python brain.py --check      # gate self-test, no key needed
.venv/bin/python brain.py --dry-run    # print the exact prompt, no key needed
.venv/bin/python brain.py              # needs GEMINI_API_KEY
.venv/bin/python render.py             # PNGs + docs/index.html

python3 publish.py check               # token, rate limit, queue, image liveness
python3 publish.py queue --ids p001    # add approved posts to the queue
python3 publish.py next --dry-run      # show what would go out
python3 publish.py next                # publish it
python3 publish.py insights            # pull metrics
python3 publish.py refresh-token       # extend the 60-day token
```

`publish.py`, `store.py` and `notify.py` are stdlib-only, so the scheduled job
has no install step that can break.

### Not posting twice

The whole design has one genuinely dangerous failure: publishing the same
carousel twice. Three things prevent it.

**A lost reply from `media_publish`.** It is the one call whose outcome cannot
be inferred from its failure — a timeout says nothing about whether Instagram
accepted the post. The row is marked `publishing` immediately before the call,
and the next run reconciles it against the account's actual feed, matching on
caption: found means published, definitively absent means back in the queue,
and an unreachable API means stop rather than guess.

**A lost state commit.** If the row that records "this went out" never reaches
`main`, the next run reads a stale `posts.db` and ships the post again. So
`tools/commit_state.sh` retries a rejected push. `posts.db` is binary and will
conflict; it keeps the runner's copy, because that is the one holding the
publish record, and then restores anything the other side queued by re-running
`publish.py queue` over `content/approved/`, which is text and merges cleanly.

**Two jobs writing at once.** `generate`, `publish` and `approve` share one
concurrency group, so they queue behind each other instead of racing.

Locally, commands that write `posts.db` fetch first and refuse if the remote has
a newer copy — otherwise a publish on the runner and a queue on your laptop
resolve as a conflict and one side is lost with no warning. Skipped in CI, where
the checkout is always fresh; `SKIP_DB_GUARD=1` overrides it when offline.

## Windows, not clock times

`publish.yml` publishes once in each window that has not been used that day.
Two windows, two posts a day, in `config.json` (three until 2026-11-30):

```
morning    12:00 – 14:30 IST
evening    20:30 – 22:30 IST     aimed at 21:00, the best hour for reels
```

Narrowed on 2026-12-01. Each of 72 reels older than two days was compared with
its own week's median, to take out the weeks the whole account rose or fell:
19:00–21:00 ran at 1.3×, after 21:00 at 1.2×, before 15:00 at 1.0× and
15:00–19:00 at 0.9×. In the morning, 10–11 was the weakest slot and 12–14 the
best, though only six reels went out then. A waiter publishes the moment a
window opens, so `after` is in practice the time a post lands.

The afternoon window was dropped on 2026-11-30: across v1 it tied with morning
(median first-day reach 12 vs 12.5) and evening beat both.

A run does not have to land inside a window. `publish.py wait` takes any run
that arrives up to 5.5 hours before an unused window and sleeps until it opens;
the publish job after it checks out afresh and asks `due` again under the
shared lock, so two waiters that wake together still post once. Publish also
wakes whenever `metrics`, `generate` or `assets` finish (`workflow_run`), since
GitHub delivers those about as often as its own cron.

It used to be two crons aimed at 08:40 and 19:40, which does not work. GitHub
runs scheduled workflows best-effort: they queue under load and are dropped
outright when it is heavy. On 2026-09-18 the 08:40 run never fired at all and
`generate` arrived 4h28m late. A minute is not something you can aim at; a
two-hour window with six attempts inside it is.

`generate.yml` polls too, every three hours, behind a gate that costs one
sqlite read — no pip install, no RSS, no Gemini unless the backlog is actually
low. Seven of the eight daily runs stop at that first step in about ten seconds.
What the frequency buys is recovery time: an empty queue refills within three
hours, so it can never cost more than one of the day's two windows.

If a window opens and there is nothing queued, `publish.py` writes an alert to
stderr and to the Actions job summary. It is the only way this system falls
behind silently, so it is the one thing that shouts.

`publish.py due` is the gate and is deliberately cheap — config and the local
database, no network — so most runs stop there, before any API
call or mailbox read. It costs 0.1s. `publish.py next --now` ignores the
windows, and so does running the workflow by hand with **now** ticked.

A fixed UTC offset rather than a timezone name, because IST has no daylight
saving: it is exactly correct and needs no tz database in the runner image.

## Carousel or reel

Every approved post is rendered both ways. Which one ships is decided when it
publishes, not when it is written — `store.format_for()`.

It used to alternate by date, so each format got every slot and no amount of
data could confuse format with time of day. That experiment is over. At 21
posts each, reels reached **5.0x** further with a 90% interval of 2.0x-6.2x,
and the gap was widening: in the week of 29 Sep a carousel reached about six
people and a reel about forty-seven.

So it is reels now, and only reels. A one-carousel-a-week arm ran until
2026-11-01 as insurance and changed nothing (25 carousels, median reach 8,
against 19 across 67 reels); it was dropped on 2026-11-26. If a reel's video
is not on the Release yet, the post stays queued for the next poll instead of
going out as a carousel. `publish.py next --format carousel` still works by hand.

`publish.py ab` reads it out: medians rather than means, because reach is
violently right-skewed and one post catching Explore would move a mean and tell
you nothing; only metrics both formats report, so watch time is printed
separately rather than inside the comparison; and a bootstrap interval rather
than a p-value, because at
this sample size a t-test's assumptions are not met. Shares per reach is the
tiebreaker — reach says Instagram showed it to more people, shares says they
passed it on, and only the second one compounds.

### v1 and v2

`config.json` `relaunch_date` (2026-11-26) splits the account in two. v1 is
the 70-day test: 92 posts from 17 Sep to 1 Nov, a 24-day pause, a median of
12 people reached per post on day one, 3.4s median watch, 8 shares in total.
v2 is everything since: reels only, five reel styles chosen by the judge,
funny-first tone, and markets, company drama and traffic as topics.
`metrics.phases` compares the two on first-day numbers (lifetime totals for
scale only), `publish.py phases` prints it, the metrics job writes it to its
summary, and the Pages dashboard leads with it — v2 and the comparison on
top, the v1 record under the queue. Followers are recorded on every metrics
pull from v2 on (table `account`); v1 has no follower history.

### Reel styles: card, tweet, chat, notify, comments

Since 2026-11-26 every generated post is written several ways: the text-card
slides, a `tweet` (setup, then a punchline about two seconds in), and where the
joke suits it a `chat` (a family/landlord/office thread), `notify` (lock-screen
notifications, the last one the punchline) and `comments` (a post from an
invented page and its comment section). Each approved post ships as ONE of
them. The judge scores how well the joke fits each shape (1-5, `style_fit`);
`brain.pick_style` takes the best fit, nudged toward the `reel_styles` weights
in `config.json` so every style keeps getting posts to measure, and writes its
reason to `style_why`. A shape scored under 3 is never used; the card is the
control and the fallback. `publish.py styles` reads the comparison out; read
it at ~30 posts each.

Each type lives in its own folder under `formats/` with a `sample.json`:
`.venv/bin/python -m formats --sample chat` previews one. See `formats/README.md`.

The writer now drafts 4-6 `landing_options` before the slides, and the judge
picks the one that actually lands (`lands`, weighted highest) — the fix for
endings that stopped instead of landing. See `slides.last_slide_is_the_LANDING`
in `brand.yaml`.

### The reel

`reel.py`, 1080×1920, ~22s. Five seconds of brand — the mark scales up, charges
to 100%, drains to 30%, and the number it lands on is the logo — then it shrinks
into the corner and becomes the watermark. Content types itself out with a caret
at 30 characters a second. The oversized ghost mark behind the text is the
progress bar: it starts at 30%, which is what the intro left you, and empties as
the reel runs out.

The cover is rendered here too, at 9:16 — not the carousel's slide 1. That is
1080×1350 against a 1080×1920 cover frame, and Instagram makes up the difference
by scaling to fill and cropping, so the text arrives oversized and running off
the tile. The cover also survives a second crop: the profile grid keeps a 4:5
slice of the middle, so the hook is centred in the whole frame and the watermark
sits below the crop line rather than at the video's margin.

**Short, since 2026-12-01.** The account's insights showed an average watch of
about 4 seconds whatever the reel's length, so most people never saw the punch
of a 20-second reel. Each style now has a budget for everything it puts on
screen (`renditions.max_shown_chars` in brand.yaml: 150 for card and tweet, 170
for chat, notify and comments, and 150 for a card's slides). A rendition over
its budget is dropped and the post falls back to a card. The outro is 2.5s,
and the conversation styles stop at 11s. The writer is shown four hand-trimmed
re-cuts first (`content/short_examples.json`), since no earlier post fits.
About 0.7s after the punch lands, a pill fades in under it: "Send this to
someone who's also 30." Shares were the only thing the long reels won, and the
pill asks for one at the moment the joke lands. The pill sits in the video, not
the outro, because nobody is still there by the outro.

Everything visual is Pillow, drawn parametrically like the cards. Pillow cannot
write H.264, so PyAV does the encode — a pip wheel with libav inside it, no
system ffmpeg and nothing to install on a runner beyond `pip install av`.
The audio track is silence: a video with no audio stream at all has historically
been rejected, and reels published through the API cannot attach Instagram's
trending audio anyway.

Reels are hosted on a GitHub Release rather than committed. A slide is 200KB and
a reel is half a megabyte, and anything committed stays in git history forever —
on a project whose entire state-passing mechanism is cloning the repo.

## Tests

`python3 tests.py` — stdlib only, so the publish job runs it with no install,
between the window gate and the post itself.

It exists because of one bug. `from datetime import time` shadowed the stdlib
`time` module that `wait_for_container` polls with, and nothing caught it:
the file imported, compiled and passed `check`. The failure only appeared
against a live Instagram container, after the container had already been
created. Anything reached only while a post is half-created needs a stub and a
test.

## Secrets

Set as repository secrets, never in the repo — it is public.

| Secret | Needed for |
|---|---|
| `IG_ACCESS_TOKEN` | everything |
| `IG_USER_ID` | publishing |
| `GEMINI_API_KEY` | generation only |
| `GH_PAT` | not used. The refresh job used to rotate `IG_ACCESS_TOKEN` with it; there is no PAT on this repo, so the job hit its own guard and failed on both of the two runs it ever had. It now emails instead — see **The token** below. |

## The token

Instagram long-lived tokens last 60 days and can only be refreshed while still
alive, so the whole account stops on a date.

`refresh-token.yml` was written to rotate the secret itself with `gh secret
set`, which needs a PAT. There is no PAT on this repo, so the job hit its own
`GH_PAT is not set` guard and exited 1. It ran twice in its life and failed
both times — nothing had ever rotated the live token.

That went unnoticed because the gauge was measuring the wrong token.
`token_days_left` called `refresh_access_token` and returned its `expires_in`,
on the reasoning that refreshing is idempotent and reading the expiry is the
useful half. It is not idempotent: the call mints a **new** token string and
reports the lifetime of that one. So `check` described a token it discarded
and printed about sixty days every time it ran, forever, and the `REFRESH IT`
alarm at fourteen days was unreachable code.

Now:

- `content/token_rotated.txt` holds the date the token in use was installed,
  and `token_days_left()` counts down from it with no network call.
- `refresh-token.yml` runs every ten days, mints nothing, and emails when
  under 21 days. Ten rather than twenty-one because the window it has to land
  in is the last fortnight of a sixty-day life, and two dropped crons could
  miss it.
- The token never travels by email. The repo is public and that mail goes to
  an ordinary inbox.

To rotate, on your own machine:

```bash
python3 publish.py refresh-token --write   # rotates, updates .env, stamps the date
```

then paste the value it prints into the `IG_ACCESS_TOKEN` repository secret and
commit `content/token_rotated.txt`. A stamped date with a stale secret in CI is
worse than no date, because it is a confident wrong answer.

## The gates

Every generated post must survive: banned phrases · no emoji in card art ·
2–3 slides · hook ≤90 chars · landing cannot end on a question · at least one
concrete detail · a source URL or `evergreen` · and **novelty — diffed against
the entire history at 72% on both body and angle.**

That last one matters most. The failure mode that kills these accounts is not
bad posts, it is the same post again around week six. The prompt also feeds the
account's own structure-overuse stats back to the model each run.

## Platform constraints worth knowing before you build this

- **No byte upload.** Meta *pulls* images from a public HTTPS URL. Hence `docs/`
  on GitHub Pages, hence the repo is public.
- **No App Review needed** to post to your own account: a Meta app in
  Development mode plus your account added as an Instagram Tester.
- **50 posts / 24h** rate limit. Two a day is not close.
- **Tokens expire at 60 days** and can only be refreshed while alive. A 90-day
  experiment dies at day 60 without a refresh job. See **The token**.
- **GitHub Actions cron is disabled after 60 days** with no commit on the default
  branch, and is delayed or dropped under load. The publish job commits the DB
  back, which doubles as the keepalive.
- **API-published Reels cannot use Instagram's trending audio.** Audio must be
  baked into the file. Relevant to the Phase 7 Reels test.
- **Per-post `profile_views` was deprecated** in Graph API v21. Available per
  media: views, reach, likes, comments, saved, shares, reposts. So shares/reach
  and saves/reach are the primary metrics; follower attribution is account-level.

## The daily loop

```
:13 / 4h   generate.yml   ONLY if fewer than 4 posts are queued:
                          trends -> generate -> judge ranks -> auto-approve
                          top 4 -> render + reel -> queue -> email you the list
:38 / 2h   assets.yml     make sure every queued post has an mp4 and a cover
:37 / 1h   publish.yml    sleep until the next unused window (up to 5.5h), then
 + after metrics/          read vetoes -> publish -> insights
   generate/assets        windows are 12:00-14:30 and 20:30-22:30 IST
on issue   command.yml    run the button that was tapped on the Pages site
every 10d  refresh-token  emails you when the 60-day token needs rotating
```

### Why nothing is aimed at a minute

GitHub does not run the cron it is given. It is best-effort: queued under load,
dropped outright when heavy. The first version aimed two crons at 08:40 and
19:40; on 2026-09-18 the 08:40 run never fired and generate arrived 4h28m late.

That was replaced with `*/20` polling into two-hour windows — and the measured
result was worse than expected. Between 12:58 and 18:19 that day the poll was
due about sixteen times and **ran once**, at 17:51, which fell between two
windows: it correctly did nothing while a post sat in the queue and the
15:00-17:00 window passed unused. `generate.yml`'s schedule has been delivered
once in its life.

So the current shape is:

- **`after` is the researched best time and nothing publishes before it.**
  `before` is the deadline, hours later, because a window only catches a poll if
  it is wide enough to be hit. A post at 16:20 beats no post.
- **No cron fires at :00, :20 or :40.** GitHub's docs say scheduled runs are
  delayed most at the start of the hour, and `*/20` aimed a third of its
  attempts at the worst minute for nothing.
- **`min_publish_gap_minutes` (90).** Widening the deadlines put one window's
  end within an hour of the next window's start, so a sparse afternoon could
  put two posts out fifty minutes apart, competing for the same audience.
  `--now` ignores it — that button means now.

- **The waiter (since 2026-11-30).** From 27 to 30 Nov the `*/20` poll was
  due ~280 times and ran 8 — the same two or three a day as the six-a-day
  generate cron and the eight-a-day metrics cron. GitHub caps delivery per
  workflow here, not per cron line, so asking more often buys nothing. One
  post a day went out, the queue reached 9 and generate stopped writing. So a
  run that lands early now sleeps into the window instead of leaving, and any
  of the ~8 runs a day across four workflows can fill it.

None of this makes the schedule reliable, and it is not meant to. It makes a
missed run cheap. The buttons on the Pages site are the backstop: if a window
is missed, **Post now** publishes in about a minute.

**There is no approval step.** The best-ranked candidates are queued
automatically and ship. Do nothing and they publish.

### Changing your mind

Every post on both Pages pages carries buttons: **Skip**, **Post now**,
**Put it back**, and **Approve this one** for a candidate the run passed over.

Pages is static and this repo is public, so no page here can hold a token —
it would be served alongside the HTML. A button therefore opens a *prefilled
issue* instead: GitHub takes the title from the query string, you are already
signed in on the phone, and one more tap files it. `command.yml` reads the
title, runs it, replies with the output and closes the issue. Two taps, no
secret in the page, and the history of every decision is a closed issue with
its run attached.

The workflow runs only for issues opened by the repo owner, and
`tools/command.py` validates the argument to `[a-z][0-9]{3}` before any step
interpolates it into a shell line. Titles that are not commands are ignored
completely, so the tracker is still a tracker.

Email remains as the fallback, for a device with no GitHub session: reply
`skip <id>` to the queue mail.

Generation is backlog-driven, and the arithmetic has to work or the gate never
trips. Publishing consumes 2/day, so a run that approves 2 leaves the queue
empty every morning, satisfies min-backlog every time, and calls Gemini daily —
the opposite of the intent. Approving 6 per run gives roughly one call every two
or three days and a 2-6 post cushion if Gemini is unavailable.

The veto is read by `publish.py` seconds before posting. Actions cannot receive
a webhook, but the publish job already runs at exactly the moment a veto
matters, so polling there makes the window real-time and costs nothing.

### Ranking

A second, separate LLM call grades each candidate 1-5 on share_trigger,
specificity, surprise and voice — asking the writer to grade its own work in the
same breath returns uniformly high marks. Repetition penalties are applied in
code afterwards, because a judge looking at one batch cannot see that the
account has published four escalating lists this week.

**These weights are guesses.** LLM self-scoring correlates weakly with what
actually gets shared. At n>=30 published posts, refit `RANK_WEIGHTS` against
real shares/reach rather than trusting the judge. Everything else is committed state
moving between jobs: `content/trends.json`, `content/candidates/`,
`content/approved/`, `docs/media/` and `posts.db` all travel through git,
because runners are ephemeral and git is the only storage this design has.

Candidates are text only. Rendering all eight daily would add ~1.7MB of PNGs a
day to a repo that also *serves* them — about 150MB over 90 days. Only the
approved post is rendered.

## Phases

1. ~~Content contract~~ · 2. ~~Seed posts~~ · 3. ~~Renderer~~ ·
4. ~~Publisher + scheduler~~ · 5. ~~Trend discovery~~ · 6. ~~First live posts~~ ·
7. 30-post run → insights → carousel vs Reel A/B ·
8. Learning loop (only at n≥60; before that it fits noise)

Fonts are SIL OFL. Everything else is a personal experiment.

To reconsider the typeface, re-download candidates from the Google Fonts repo,
point `config.json` at one, then run `tools/make_mark_svg.py` and `render.py` —
cards, ghost, watermark and logo all follow.
