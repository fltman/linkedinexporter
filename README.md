# LinkedIn Personal Archive

[![Support me on Patreon](https://img.shields.io/badge/Patreon-Support%20my%20work-FF424D?style=flat&logo=patreon&logoColor=white)](https://www.patreon.com/AndersBjarby)

Scrapes your own LinkedIn posts into a **SQLite database** (text and metadata)
plus a **content-addressed media store** on disk (images and video). Built to be
run daily: each run walks back only as far as the newest post it already holds,
so the day-to-day scraping footprint stays small.

LinkedIn lets you download articles, but not your regular posts. This fills that
gap, and — unlike LinkedIn's own export — it keeps the media.

## Why a database

Earlier versions wrote timestamped folders of JSON. That made every run a fresh
full export, with no way to ask "what's new?" or "what did I write about X?".
The database gives deduplication by post URN, full-text search, and a record of
every run.

## Layout

```
archive/                     # gitignored - your data
├── linkedin.db              # posts, articles, comments, media index, run log
├── media/
│   ├── image/ab/ab3f….jpg   # content-addressed: identical bytes stored once
│   └── video/7c/7c91….mp4
└── browser-profile/         # Playwright profile holding your LinkedIn session
```

## Setup

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
./venv/bin/playwright install chromium
```

## Commands

All commands take `--archive DIR` (default `./archive`, or `$ARCHIVE_DIR`).

### `login` — establish the session, once

```bash
./venv/bin/python linkedin_exporter.py login
```

Opens a visible browser. Log in normally, complete 2FA, press Enter. The session
is stored in `archive/browser-profile/` so later runs need no interaction.
Re-run this whenever the session expires.

### `export` — the daily catch-up

```bash
./venv/bin/python linkedin_exporter.py export              # visible browser
./venv/bin/python linkedin_exporter.py export --headless   # for scheduled runs
```

By default the cutoff is **two days before the newest post already in the
database**, so a routine run stops after a handful of scrolls. The overlap
covers posts published while a previous run was mid-scroll.

- `--since 2026-04-21` — explicit cutoff (`YYYY-MM-DD` or `YYYYMMDD`)
- `--all` — no cutoff, walk the full history
- `--max-scrolls N` — hard ceiling on work per run
- `--no-media` — record media URLs without downloading

It stops on whichever comes first: three posts below the cutoff, the scroll
limit, or five scrolls with nothing new.

Exit codes: **2** = session expired, run `login` again. **3** = another run
already holds the browser profile; close that Chromium window. A lock left by a
crashed run is detected and cleared automatically, so the scheduled job cannot
be wedged permanently by one bad exit. **4** = the run recognised no posts at
all, not even ones already held. A healthy catch-up always re-sees the newest
post in the database, so this means the activity URL is wrong (set
`LINKEDIN_PROFILE`; the `/in/me/` alias no longer lists posts) or LinkedIn has
changed its markup again.

### `import-archive` / `import-export` — load older archives

```bash
./venv/bin/python linkedin_exporter.py import-archive /path/to/data20260422
./venv/bin/python linkedin_exporter.py import-export exports/export_20251225_002436
```

`import-archive` reads a browser-scraped archive (a `_raw/` folder of JSON);
`import-export` reads this tool's older `post_NNNN/post.json` layout, ingesting
the downloaded media files into the content store.

### `import-media` — rescue media from a lost export

```bash
./venv/bin/python linkedin_exporter.py import-media /path/to/media \
    --link-from-site /path/to/generated/archive
```

Takes a folder of media files whose originating export is gone and hashes the
bytes into the content store. Files are preserved even when no post matches —
losing the bytes is unrecoverable, losing the link is not. `--link-from-site`
points at generated blog archive HTML and links files to posts by matching runs
of words in the body text.

### `backfill` — recover media whose URLs died

```bash
./venv/bin/python linkedin_exporter.py backfill --limit 20
```

LinkedIn media URLs are signed and expire within weeks. Any archive that stored
only URLs has dead links. This re-visits those posts to obtain freshly signed
URLs and downloads the bytes. Deliberately throttled — keep `--limit` small and
spread it over days.

### `docs` — format reference for other projects

```bash
./venv/bin/python linkedin_exporter.py docs
```

Writes `archive/FORMAT.md`: the layout, every table and column with its meaning,
the conventions a consumer needs (URN aliasing, media that has no bytes, media
that has no post), and working SQL and Python recipes. Tables and columns are
introspected from the live database, so the reference cannot drift from the
schema. The daily job regenerates it after each successful run.

### `stats` / `search`

```bash
./venv/bin/python linkedin_exporter.py stats
./venv/bin/python linkedin_exporter.py search transcriber
./venv/bin/python linkedin_exporter.py search "AI AND sverige"
```

Search is SQLite FTS5 with diacritic folding, so `langre` matches `längre`. It
covers post text and article bodies, and accepts FTS5 syntax (`AND`, `OR`,
`NEAR`, `"exact phrase"`, `prefix*`).

## Scheduling

```bash
./scripts/install_schedule.sh              # install the launchd agent
./scripts/install_schedule.sh --run-now    # trigger a run
./scripts/install_schedule.sh --remove     # uninstall
```

Runs daily at 08:20 plus up to 45 minutes of random jitter, so runs never land
on the same clock minute. Output goes to `logs/catchup-YYYY-MM.log`. If the
session expires, or a run recognises no posts at all, you get a macOS
notification instead of a silent failure.

Tune via the wrapper's environment: `MAX_SCROLLS` (default 15), `NO_JITTER=1`.

## Keeping the footprint small

The point of the daily cadence is that no single run looks like bulk scraping:

- The cutoff stops each run within a few scrolls of the top of your feed.
- Delays between actions are randomised (`RATE_LIMIT_MIN_DELAY` /
  `RATE_LIMIT_MAX_DELAY` in `.env`, default 2–5s).
- Media downloads are spaced 0.5–1.5s apart.
- Scheduled start time is jittered by up to 45 minutes.
- Media already stored is never re-fetched.

If you need a big historical sweep, prefer many small `backfill --limit 20` runs
over one large `export --all`.

## What is in the archive today

| source | contributed |
|---|---|
| `data20260422` browser scrape | 570 posts, 20 articles, 638 comments — URLs only, all expired |
| `export_20251225_002436` (this tool) | 43 posts the scrape missed, plus 95 media files |
| `anders.bjarby.com/media` | 530 media files rescued from a lost export |

613 posts spanning 2016-03-13 to 2026-04-22; 625 media files (~3.0 GB) stored,
358 media URLs recorded as expired.

**Still missing:** the `posts.json` from `export_20251117_010005`, which lived on
`/Volumes/work/linkedinexport`. It holds the URL-to-filename mapping for the
rescued media, so mounting that drive would let most of the 444 currently
unlinked files be attached to their posts by filename hash.

## Schema

| table | holds |
|---|---|
| `posts` | one row per post URN: text, author, exact `posted_at`, repost flag, provenance |
| `media` | one row per remote URL: `status` (pending/stored/expired/failed), sha256, local path |
| `post_media` | which media belongs to which post, in order |
| `hashtags` | normalised, lowercased, one row per post/tag |
| `articles` | Pulse articles with full body |
| `comments` | comments you wrote, keyed by a content hash |
| `post_aliases` | secondary URNs (a post's permalink URN often differs from its feed URN) |
| `runs` | every run: mode, cutoff, counts, status |
| `posts_fts`, `articles_fts` | FTS5 indexes, kept in sync by triggers |

**Post dates are exact.** A LinkedIn activity id embeds its creation time in its
high bits (`id >> 22` = epoch ms), so `posted_at` is derived from the URN rather
than from relative labels like `"3mo"`.

**Nothing is overwritten with less.** `upsert_post` only widens what is already
stored — a later scrape that truncates text cannot destroy a fuller copy.

## Notes

- `.env` holds `LINKEDIN_PROFILE`, `OUTPUT_DIR`, and the rate-limit settings.
- `archive/` is gitignored: it contains your data *and* your session cookies.
- Only archive your own data or public profiles you may lawfully archive, and
  keep the rate limits conservative.

## Older documents

`QUICKSTART.md`, `PARSING_GUIDE.md`, `TROUBLESHOOTING.md`, `CHANGELOG.md` and
the `check_database.py` / `debug_*.py` helpers describe the pre-database design
and have not been updated.

## License

CC-BY Anders Bjarby
