#!/usr/bin/env python3
"""LinkedIn personal archive.

Scrapes your activity feed into a SQLite database (text and metadata) plus a
content-addressed media store on disk (images and video). Designed to be run
daily: each run only walks back far enough to reach posts it already has, so
the scraping footprint stays small.

    python linkedin_exporter.py login          # once, to establish a session
    python linkedin_exporter.py import-archive PATH
    python linkedin_exporter.py export         # daily catch-up
    python linkedin_exporter.py stats | search QUERY | backfill
"""

import argparse
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from linkedin_archive import docs as archive_docs
from linkedin_archive.db import Archive
from linkedin_archive.importer import (import_archive, import_legacy_export,
                                        import_media_folder, link_site_archive)
from linkedin_archive.util import (clean_text, extract_hashtags,
                                   is_content_image, now_iso, urn_to_datetime)

load_dotenv()

DEFAULT_ARCHIVE = Path(__file__).parent / 'archive'
ACTIVITY_URL = 'https://www.linkedin.com/feed/update/{urn}/'
LOGGED_OUT_MARKERS = ('/login', '/authwall', '/checkpoint', '/uas/login', 'linkedin.com/signup')
EXIT_LOGIN_REQUIRED = 2
EXIT_PROFILE_LOCKED = 3
# A run that recognised no posts at all, not even old ones. A healthy catch-up
# always re-sees the newest post it holds, so this means the page is wrong or
# LinkedIn changed its markup - not "nothing new today".
EXIT_NOTHING_SEEN = 4

# LinkedIn's feed markup since October 2026 has hashed class names and no
# data-urn. What survived are accessibility labels, test ids and links.
POST_MENU_RE = re.compile(r'^Open control menu for post by (.+)$')
# The permalink names the activity itself (for a repost, the repost) but only
# some posts carry it. Own posts always carry the analytics link, which names
# the original post. Reposts of other people's posts carry neither and are
# skipped: without a URN they can neither be dated nor deduplicated.
POST_URN_LINKS = (re.compile(r'/feed/update/(urn:li:activity:\d+)'),
                  re.compile(r'/analytics/post-summary/(urn:li:activity:\d+)'))
POST_TIME_RE = re.compile(r'^(\d+(s|m|h|d|w|mo|yr)|[A-Z][a-z]{2} \d{1,2}(, \d{4})?)( • Edited)?$')
REPOST_RE = re.compile(r'^\s*reposted this\s*$')


class ProfileLockedError(RuntimeError):
    """The browser profile is held by another live run."""

# How far back a catch-up run re-checks past the newest post we already hold.
# Covers posts that were published while a previous run was mid-scroll.
CATCHUP_OVERLAP = timedelta(days=2)

# LinkedIn's auth cookie. Everything else in the jar is anonymous tracking.
AUTH_COOKIE = 'li_at'
# How long a rescued session cookie is kept alive on disk.
SESSION_TTL_DAYS = 180


class LinkedInScraper:
    def __init__(self, archive: Archive, profile_dir: Path, headless: bool = False,
                 since: Optional[datetime] = None, max_scrolls: Optional[int] = None,
                 profile_url: Optional[str] = None, download_media: bool = True):
        self.archive = archive
        self.profile_dir = Path(profile_dir)
        self.headless = headless
        self.since = since
        self.max_scrolls = max_scrolls
        self.profile_url = profile_url or os.getenv('LINKEDIN_PROFILE')
        self.download_media = download_media

        self.min_delay = float(os.getenv('RATE_LIMIT_MIN_DELAY', '2'))
        self.max_delay = float(os.getenv('RATE_LIMIT_MAX_DELAY', '5'))

        self.context = None
        self.page = None
        self.known_urns = archive.known_urns()
        self.seen_this_run = set()
        self.urns_visible = set()
        self.posts_new = 0
        self.posts_seen = 0
        self.media_new = 0
        self.media_failed = 0

    # ------------------------------------------------------------ browser

    def clear_stale_lock(self):
        """Drop a SingletonLock left behind by a crashed or killed run.

        Chromium's lock is a symlink named <host>-<pid>. If that pid is gone the
        lock is stale and would otherwise block every future run forever - which
        would silently kill the scheduled job. A lock held by a live process is
        left alone; removing it risks corrupting that profile.
        """
        lock = self.profile_dir / 'SingletonLock'
        try:
            target = os.readlink(lock)
        except OSError:
            return None
        tail = target.rsplit('-', 1)[-1]
        if not tail.isdigit():
            return None
        pid = int(tail)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            for name in ('SingletonLock', 'SingletonCookie', 'SingletonSocket'):
                (self.profile_dir / name).unlink(missing_ok=True)
            print(f'Cleared stale browser lock left by pid {pid}')
            return None
        except PermissionError:
            pass
        return pid

    def open(self, playwright):
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        holder = self.clear_stale_lock()
        try:
            self.context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(self.profile_dir),
                headless=self.headless,
                viewport={'width': 1440, 'height': 900},
                args=['--disable-blink-features=AutomationControlled'],
            )
        except PlaywrightError as exc:
            if 'ProcessSingleton' not in str(exc):
                raise
            raise ProfileLockedError(
                f'browser profile is in use by pid {holder}' if holder
                else 'browser profile is in use by another run') from None
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        self.page.set_default_timeout(60000)

    def close(self):
        if self.context:
            self.context.close()

    def random_delay(self):
        time.sleep(random.uniform(self.min_delay, self.max_delay))

    @property
    def session_file(self):
        return self.archive.root / 'session-cookies.json'

    def save_session(self):
        """Snapshot auth cookies, promoting session cookies to persistent ones.

        Chromium drops session cookies when the browser exits. LinkedIn issues
        several that way, so an unattended job that restarts the browser loses
        the login and fails every run afterwards with nothing to show for it.
        """
        try:
            cookies = [c for c in self.context.cookies()
                       if 'linkedin' in (c.get('domain') or '')]
        except Exception:
            return False
        if not any(c.get('name') == AUTH_COOKIE for c in cookies):
            return False
        horizon = time.time() + SESSION_TTL_DAYS * 86400
        for cookie in cookies:
            expires = cookie.get('expires')
            if not expires or expires < 0 or expires < time.time():
                cookie['expires'] = horizon
        self.session_file.write_text(json.dumps(cookies, indent=2))
        os.chmod(self.session_file, 0o600)
        return True

    def restore_session(self) -> bool:
        """Re-inject saved cookies when the profile has lost the auth cookie."""
        if not self.session_file.is_file():
            return False
        try:
            saved = json.loads(self.session_file.read_text())
        except (OSError, ValueError):
            return False
        live = {c.get('name') for c in self.context.cookies()
                if 'linkedin' in (c.get('domain') or '')}
        if AUTH_COOKIE in live:
            return False
        try:
            self.context.add_cookies(saved)
        except Exception:
            return False
        return True

    def logged_in(self) -> bool:
        """Check session validity by loading the feed and inspecting the URL."""
        self.restore_session()
        self.page.goto('https://www.linkedin.com/feed/',
                       wait_until='domcontentloaded', timeout=60000)
        time.sleep(2)
        if any(marker in self.page.url for marker in LOGGED_OUT_MARKERS):
            return False
        self.save_session()
        return True

    def activity_url(self) -> str:
        if self.profile_url:
            url = self.profile_url.rstrip('/')
            return url if '/recent-activity/' in url else f'{url}/recent-activity/all/'
        self.page.goto('https://www.linkedin.com/in/me/',
                       wait_until='domcontentloaded', timeout=60000)
        time.sleep(2)
        base = self.page.url.rstrip('/').split('?')[0]
        return f'{base}/recent-activity/all/'

    def expand_see_more(self):
        try:
            buttons = self.page.query_selector_all(
                'button[data-testid="expandable-text-button"]:has-text("more")')
        except Exception:
            return
        for button in buttons:
            try:
                if button.is_visible():
                    button.click(timeout=2000)
                    time.sleep(0.15)
            except Exception:
                continue

    # -------------------------------------------------------------- media

    def fetch_bytes(self, url: str):
        """Fetch media, preferring the browser context so cookies come along."""
        if self.context:
            try:
                response = self.context.request.get(url, timeout=45000)
                if response.ok:
                    return response.body(), response.headers.get('content-type', ''), response.status
                return None, '', response.status
            except Exception:
                pass
        try:
            response = requests.get(url, timeout=45)
            if response.ok:
                return response.content, response.headers.get('content-type', ''), response.status_code
            return None, '', response.status_code
        except requests.RequestException:
            return None, '', None

    def store_media(self, urn: str, urls, kind: str):
        for position, url in enumerate(urls):
            media_id = self.archive.link_media(urn, url, kind, position)
            row = self.archive.conn.execute(
                'SELECT status FROM media WHERE id = ?', (media_id,)).fetchone()
            if row['status'] == 'stored' or not self.download_media:
                continue
            time.sleep(random.uniform(0.5, 1.5))
            content, content_type, status = self.fetch_bytes(url)
            if content:
                self.archive.store_bytes(media_id, content, content_type)
                self.media_new += 1
            else:
                self.archive.mark_media(
                    media_id, 'expired' if status == 403 else 'failed', status)
                self.media_failed += 1

    # ------------------------------------------------------------ parsing

    @staticmethod
    def parse_post(container) -> Optional[dict]:
        """Pull one post's fields out of its feed list item."""
        urn = ''
        for pattern in POST_URN_LINKS:
            link = container.find('a', href=pattern)
            if link:
                urn = pattern.search(link['href']).group(1)
                break
        if not urn:
            return None

        text = ''
        box = container.find(attrs={'data-testid': 'expandable-text-box'})
        if box:
            # The "…more" toggle sits inside the text box; keep it out.
            text = clean_text(' '.join(s for s in box.find_all(string=True)
                                       if not s.find_parent('button')))

        menu = container.find(attrs={'aria-label': POST_MENU_RE})
        author = POST_MENU_RE.match(menu['aria-label']).group(1) if menu else ''
        stamp = container.find(string=POST_TIME_RE)
        timestamp_raw = clean_text(stamp) if stamp else ''

        header = ''
        reposted = container.find(string=REPOST_RE)
        if reposted:
            header = clean_text(reposted.parent.get_text(separator=' ', strip=True))

        images, videos = [], []
        for img in container.find_all('img'):
            src = img.get('src', '')
            if is_content_image(src) and src not in images:
                images.append(src)
        for video in container.find_all('video'):
            for src in (video.get('src'), video.get('data-sources')):
                if src and src.startswith('http') and src not in videos:
                    videos.append(src)

        if not text and not images and not videos:
            return None

        return {
            'urn': urn,
            'author': author,
            'text': text,
            'timestamp_raw': timestamp_raw,
            'header': header or None,
            'is_repost': bool(header and 'repost' in header.lower()),
            'is_own': True,
            'hashtags': extract_hashtags(text),
            'images': images,
            'videos': videos,
        }

    def scan_page(self):
        """Parse every post container currently in the DOM. Returns (new, old)."""
        soup = BeautifulSoup(self.page.content(), 'html.parser')
        containers = [item for item in soup.find_all(attrs={'role': 'listitem'})
                      if item.find(attrs={'aria-label': POST_MENU_RE})]

        new_count, old_count = 0, 0
        for container in containers:
            post = self.parse_post(container)
            if not post:
                continue
            urn = post['urn']
            self.urns_visible.add(urn)

            # Cutoff is checked before dedup so that posts already in the
            # database still signal "we have reached the old stuff, stop".
            posted_at = urn_to_datetime(urn)
            if self.since and posted_at and posted_at < self.since:
                old_count += 1
                continue
            if urn in self.seen_this_run:
                continue
            self.seen_this_run.add(urn)
            if urn in self.known_urns:
                self.posts_seen += 1
                continue

            is_new = self.archive.upsert_post(post, 'exporter')
            self.known_urns.add(urn)
            if is_new:
                self.posts_new += 1
                new_count += 1
                stamp = f'{posted_at:%Y-%m-%d}' if posted_at else '????-??-??'
                preview = (post['text'] or '')[:60]
                print(f"  + {stamp} {preview}")
            self.store_media(urn, post['images'], 'image')
            self.store_media(urn, post['videos'], 'video')
            self.archive.conn.commit()

        return new_count, old_count

    # ------------------------------------------------------------- export

    def run(self) -> str:
        url = self.activity_url()
        print(f'Activity feed: {url}')
        self.page.goto(url, wait_until='domcontentloaded', timeout=60000)
        self.random_delay()

        quiet_scrolls, scrolls = 0, 0
        reason = 'end of feed'
        while True:
            scrolls += 1
            self.expand_see_more()
            new_count, old_count = self.scan_page()
            print(f'  scroll {scrolls}: +{new_count} new, {old_count} below cutoff')

            if self.since and old_count >= 3:
                reason = f'reached posts older than {self.since:%Y-%m-%d}'
                break
            if self.max_scrolls and scrolls >= self.max_scrolls:
                reason = f'scroll limit ({self.max_scrolls}) reached'
                break
            quiet_scrolls = quiet_scrolls + 1 if new_count == 0 else 0
            if quiet_scrolls >= 5:
                reason = 'no new posts in 5 scrolls'
                break

            self.page.evaluate('window.scrollTo(0, document.body.scrollHeight)')
            self.random_delay()
            self.page.evaluate('window.scrollBy(0, -250)')
            time.sleep(0.5)
        return reason

    def backfill_media(self, limit: int):
        """Re-visit posts whose media URLs died, to capture freshly signed ones."""
        rows = self.archive.conn.execute(
            """SELECT DISTINCT pm.urn FROM post_media pm
                 JOIN media m ON m.id = pm.media_id
                WHERE m.status IN ('expired', 'failed')
                ORDER BY pm.urn DESC LIMIT ?""", (limit,)).fetchall()
        print(f'Backfilling media for {len(rows)} post(s)')
        for index, row in enumerate(rows, 1):
            urn = row['urn']
            try:
                self.page.goto(ACTIVITY_URL.format(urn=urn),
                               wait_until='domcontentloaded', timeout=60000)
                time.sleep(2)
                self.expand_see_more()
                soup = BeautifulSoup(self.page.content(), 'html.parser')
                images = [i.get('src', '') for i in soup.find_all('img')
                          if is_content_image(i.get('src', ''))]
                videos = [v.get('src') for v in soup.find_all('video')
                          if (v.get('src') or '').startswith('http')]
                print(f'  [{index}/{len(rows)}] {urn}: {len(images)} img, {len(videos)} vid')
                self.store_media(urn, images, 'image')
                self.store_media(urn, videos, 'video')
                self.archive.conn.commit()
            except Exception as exc:
                print(f'  [{index}/{len(rows)}] {urn}: failed ({exc})')
            self.random_delay()


# ---------------------------------------------------------------- commands

def parse_date(raw: str) -> datetime:
    for fmt in ('%Y-%m-%d', '%Y%m%d'):
        try:
            return datetime.strptime(raw.strip(), fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    raise argparse.ArgumentTypeError(f'unrecognised date {raw!r} (use YYYY-MM-DD)')


def resolve_since(archive: Archive, args) -> Optional[datetime]:
    """Explicit --since wins; --all disables the cutoff; otherwise catch up."""
    if args.all:
        return None
    if args.since:
        return args.since
    newest = archive.last_post_datetime()
    if not newest:
        return None
    return datetime.fromisoformat(newest) - CATCHUP_OVERLAP


def with_browser(archive, args, headless):
    """Open a browser, verify the session, and hand back a ready scraper."""
    scraper = LinkedInScraper(
        archive, profile_dir=Path(args.archive) / 'browser-profile',
        headless=headless, profile_url=getattr(args, 'profile', None),
        since=None, max_scrolls=getattr(args, 'max_scrolls', None),
        download_media=not getattr(args, 'no_media', False))
    return scraper


def cmd_login(args):
    with Archive(args.archive) as archive:
        scraper = with_browser(archive, args, headless=False)
        with sync_playwright() as playwright:
            try:
                scraper.open(playwright)
                if scraper.logged_in():
                    print('Already logged in - session is valid.')
                    return 0
                scraper.page.goto('https://www.linkedin.com/login',
                                  wait_until='domcontentloaded')
                print('\n' + '=' * 60)
                print('Log in to LinkedIn in the browser window (complete 2FA).')
                print('Then press Enter here.')
                print('=' * 60)
                input()
                if scraper.logged_in():
                    print(f'Session stored in {scraper.profile_dir}')
                    if scraper.session_file.is_file():
                        print(f'Auth cookies snapshotted to {scraper.session_file}')
                    return 0
                print('Still not logged in - nothing was saved.')
                return 1
            except ProfileLockedError as exc:
                print(f'{exc}. Close that browser window and re-run.', file=sys.stderr)
                return EXIT_PROFILE_LOCKED
            finally:
                scraper.close()


def cmd_export(args):
    with Archive(args.archive) as archive:
        since = resolve_since(archive, args)
        scraper = with_browser(archive, args, headless=args.headless)
        scraper.since = since

        print(f'Archive: {archive.db_path}')
        print(f'Known posts: {len(scraper.known_urns)}')
        print('Cutoff: ' + (f'{since:%Y-%m-%d %H:%M}Z' if since else 'none (full history)'))

        run_id = archive.start_run('export', since.isoformat() if since else None)
        status, reason, exit_code = 'ok', '', 0
        with sync_playwright() as playwright:
            try:
                scraper.open(playwright)
                if not scraper.logged_in():
                    status = 'login-required'
                    reason = 'session expired; run: login'
                    exit_code = EXIT_LOGIN_REQUIRED
                else:
                    reason = scraper.run()
                    if not scraper.urns_visible:
                        status = 'nothing-seen'
                        reason = f'no posts recognised ({reason})'
                        exit_code = EXIT_NOTHING_SEEN
            except ProfileLockedError as exc:
                status, reason = 'profile-locked', str(exc)
                exit_code = EXIT_PROFILE_LOCKED
            except KeyboardInterrupt:
                status, reason = 'interrupted', 'stopped by user'
            except Exception as exc:
                status, reason = 'error', str(exc)
                raise
            finally:
                scraper.close()
                archive.finish_run(run_id, status, reason,
                                   posts_new=scraper.posts_new,
                                   posts_seen=scraper.posts_seen,
                                   media_new=scraper.media_new,
                                   media_failed=scraper.media_failed)
        if exit_code == EXIT_NOTHING_SEEN:
            print('\nNo posts recognised on the activity feed, not even old ones. '
                  'Check LINKEDIN_PROFILE, or LinkedIn has changed its markup.',
                  file=sys.stderr)
            return exit_code
        if exit_code == EXIT_PROFILE_LOCKED:
            print(f'\n{reason}. Close that browser window (or finish the pending '
                  'login) and re-run.', file=sys.stderr)
            return exit_code
        if exit_code:
            print('\nNot logged in. Run:  python linkedin_exporter.py login',
                  file=sys.stderr)
            return exit_code
        print(f'\nStopped: {reason}')
        print(f'New posts: {scraper.posts_new} | already held: {scraper.posts_seen} | '
              f'media stored: {scraper.media_new} | media failed: {scraper.media_failed}')
    return 0


def cmd_backfill(args):
    with Archive(args.archive) as archive:
        scraper = with_browser(archive, args, headless=args.headless)
        run_id = archive.start_run('backfill')
        status, reason, exit_code = 'ok', f'limit={args.limit}', 0
        with sync_playwright() as playwright:
            try:
                scraper.open(playwright)
                if not scraper.logged_in():
                    status, reason = 'login-required', 'session expired'
                    exit_code = EXIT_LOGIN_REQUIRED
                else:
                    scraper.backfill_media(args.limit)
            except ProfileLockedError as exc:
                status, reason = 'profile-locked', str(exc)
                exit_code = EXIT_PROFILE_LOCKED
            except KeyboardInterrupt:
                status, reason = 'interrupted', 'stopped by user'
            finally:
                scraper.close()
                archive.finish_run(run_id, status, reason,
                                   media_new=scraper.media_new,
                                   media_failed=scraper.media_failed)
        if exit_code == EXIT_PROFILE_LOCKED:
            print(f'{reason}. Close that browser window and re-run.', file=sys.stderr)
            return exit_code
        if exit_code:
            print('Not logged in. Run:  python linkedin_exporter.py login',
                  file=sys.stderr)
            return exit_code
        print(f'\nMedia stored: {scraper.media_new} | still failing: {scraper.media_failed}')
    return 0


def cmd_import(args):
    with Archive(args.archive) as archive:
        print(f'Importing {args.source} into {archive.db_path}')
        import_archive(archive, args.source, source_label=args.label,
                       media_status=args.media_status)
    return 0


def cmd_import_legacy(args):
    with Archive(args.archive) as archive:
        print(f'Importing {args.source} into {archive.db_path}')
        import_legacy_export(archive, args.source, source_label=args.label)
    return 0


def cmd_import_media(args):
    with Archive(args.archive) as archive:
        print(f'Ingesting media from {args.source}')
        index = import_media_folder(archive, args.source, source_label=args.label)
        if args.link_from_site:
            print(f'Linking via blog archive {args.link_from_site}')
            link_site_archive(archive, args.link_from_site, index)
        orphans = archive.conn.execute(
            """SELECT COUNT(*) FROM media m WHERE m.source = ?
                 AND NOT EXISTS (SELECT 1 FROM post_media WHERE media_id = m.id)""",
            (args.label,)).fetchone()[0]
        print(f'  {orphans} rescued file(s) remain unlinked to any post')
    return 0


def cmd_docs(args):
    with Archive(args.archive) as archive:
        target = Path(args.output) if args.output else archive.root / 'FORMAT.md'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(archive_docs.generate(archive), encoding='utf-8')
        print(f'Wrote {target}')
    return 0


def cmd_stats(args):
    with Archive(args.archive) as archive:
        stats = archive.stats()
        print(f'Archive: {archive.db_path}')
        print(f"  posts        {stats['posts']} ({stats['reposts']} reposts)")
        print(f"  articles     {stats['articles']}")
        print(f"  comments     {stats['comments']}")
        print(f"  media        {stats['media_stored']} stored, "
              f"{stats['media_expired']} expired, {stats['media_pending']} pending "
              f"({stats['media_bytes'] / 1e6:.1f} MB)")
        if stats['oldest']:
            print(f"  range        {stats['oldest'][:10]} .. {stats['newest'][:10]}")
        rows = archive.conn.execute(
            'SELECT started_at, mode, status, posts_new, media_new FROM runs '
            'ORDER BY id DESC LIMIT 5').fetchall()
        if rows:
            print('  recent runs:')
            for row in rows:
                print(f"    {row['started_at']}  {row['mode']:9} {row['status']:15} "
                      f"+{row['posts_new'] or 0} posts, +{row['media_new'] or 0} media")
    return 0


def cmd_search(args):
    with Archive(args.archive) as archive:
        query = ' '.join(args.query)
        rows = archive.conn.execute(
            """SELECT p.posted_at, p.text FROM posts_fts f
                 JOIN posts p ON p.urn = f.urn
                WHERE posts_fts MATCH ? ORDER BY p.posted_at DESC LIMIT ?""",
            (query, args.limit)).fetchall()
        print(f'{len(rows)} post(s) matching {query!r}')
        for row in rows:
            print(f"  {(row['posted_at'] or '')[:10]}  {(row['text'] or '')[:100]}")
        arts = archive.conn.execute(
            """SELECT a.published_at, a.title FROM articles_fts f
                 JOIN articles a ON a.url = f.url
                WHERE articles_fts MATCH ? LIMIT ?""", (query, args.limit)).fetchall()
        if arts:
            print(f'{len(arts)} article(s):')
            for row in arts:
                print(f"  {row['published_at'] or '':10}  {row['title']}")
    return 0


def main():
    parser = argparse.ArgumentParser(description='LinkedIn personal archive')
    parser.add_argument('--archive', default=os.getenv('ARCHIVE_DIR', str(DEFAULT_ARCHIVE)),
                        help='Archive directory (database + media store)')
    subparsers = parser.add_subparsers(dest='command', required=True)

    login = subparsers.add_parser('login', help='Log in once and store the session')
    login.add_argument('--profile', help='Profile URL override')
    login.set_defaults(func=cmd_login)

    export = subparsers.add_parser('export', help='Scrape new posts into the archive')
    export.add_argument('--since', type=parse_date, metavar='DATE',
                        help='Only posts newer than DATE (default: catch up from newest held)')
    export.add_argument('--all', action='store_true', help='No cutoff - walk the full history')
    export.add_argument('--max-scrolls', type=int, help='Stop after N scrolls')
    export.add_argument('--headless', action='store_true', help='Run without a visible window')
    export.add_argument('--no-media', action='store_true', help='Record media URLs but skip downloads')
    export.add_argument('--profile', help='Profile URL override')
    export.set_defaults(func=cmd_export)

    backfill = subparsers.add_parser(
        'backfill', help='Re-visit old posts to recapture expired media')
    backfill.add_argument('--limit', type=int, default=20,
                          help='How many posts to re-visit (default: 20)')
    backfill.add_argument('--headless', action='store_true')
    backfill.add_argument('--profile', help='Profile URL override')
    backfill.set_defaults(func=cmd_backfill)

    imp = subparsers.add_parser('import-archive', help='Import a previously scraped archive')
    imp.add_argument('source', help='Directory containing a _raw/ folder')
    imp.add_argument('--label', default='archive-20260422', help='Source label recorded per row')
    imp.add_argument('--media-status', default='expired', choices=['expired', 'pending'],
                     help="'expired' if the stored URLs are dead (default)")
    imp.set_defaults(func=cmd_import)

    legacy = subparsers.add_parser(
        'import-export', help="Import an older post_NNNN/post.json export of this tool")
    legacy.add_argument('source', help='Directory containing post_0001/ ... folders')
    legacy.add_argument('--label', default=None)
    legacy.set_defaults(func=cmd_import_legacy)

    media = subparsers.add_parser(
        'import-media', help='Preserve a folder of media files from a lost export')
    media.add_argument('source', help='Directory of image_*/video_* files')
    media.add_argument('--label', default='media-rescue')
    media.add_argument('--link-from-site', metavar='DIR',
                       help='Generated blog archive (*.html) used to map files to posts')
    media.set_defaults(func=cmd_import_media)

    docs = subparsers.add_parser(
        'docs', help='Write a format reference for other projects to consume')
    docs.add_argument('--output', metavar='PATH',
                      help='Where to write it (default: <archive>/FORMAT.md)')
    docs.set_defaults(func=cmd_docs)

    stats = subparsers.add_parser('stats', help='Show archive contents')
    stats.set_defaults(func=cmd_stats)

    search = subparsers.add_parser('search', help='Full-text search the archive')
    search.add_argument('query', nargs='+')
    search.add_argument('--limit', type=int, default=20)
    search.set_defaults(func=cmd_search)

    args = parser.parse_args()
    sys.exit(args.func(args))


if __name__ == '__main__':
    main()
