"""Import the April 2026 browser-scraped archive into the SQLite archive.

That archive was produced by a different tool and only ever stored media as
URLs. Those URLs are signed and have long since expired, so their media rows
are recorded with status 'expired' rather than 'pending' - there is nothing to
retry until the posts are re-visited on LinkedIn (see the backfill command).
"""

import json
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from .util import extract_hashtags, is_content_image, urn_to_datetime

PERMALINK_URN = re.compile(r'urn:li:activity:\d+')


def _parse_article_date(raw):
    """'April 10, 2026' -> '2026-04-10'."""
    for fmt in ('%B %d, %Y', '%b %d, %Y'):
        try:
            return datetime.strptime(raw.strip(), fmt).date().isoformat()
        except (ValueError, AttributeError):
            continue
    return None


def _slug(url):
    return url.rstrip('/').split('/')[-1]


def import_archive(archive, source_dir, source_label='archive-20260422',
                   media_status='expired', verbose=True):
    """Load posts, articles and comments from a scraped archive directory."""
    root = Path(source_dir).expanduser()
    raw = root / '_raw'
    if not raw.is_dir():
        raise FileNotFoundError(f'no _raw directory under {root}')

    counts = dict(posts_new=0, posts_seen=0, media=0, articles_new=0,
                  comments_new=0, aliases=0)

    # ---------------------------------------------------------- posts
    posts_file = raw / 'linkedin_posts.json'
    if posts_file.exists():
        for item in json.loads(posts_file.read_text(encoding='utf-8')):
            urn = item.get('urn')
            if not urn:
                continue
            text = item.get('text') or ''
            record = {
                'urn': urn,
                'author': item.get('actor'),
                'text': text,
                'timestamp_raw': item.get('time'),
                'is_own': bool(item.get('isOwn')),
                # The scraper only set `header` on reshares, and its 101 hits
                # match the archive's reposts/ folder exactly.
                'is_repost': bool(item.get('header')),
                'header': item.get('header') or None,
                'permalink': item.get('permalink') or None,
                'article_url': item.get('articleUrl') or None,
                'reactions_text': item.get('reactionsText') or None,
                'comments_text': item.get('commentsText') or None,
                'hashtags': extract_hashtags(text),
                'raw': item,
            }
            if archive.upsert_post(record, source_label):
                counts['posts_new'] += 1
            else:
                counts['posts_seen'] += 1

            # The permalink often carries a different activity id than the feed
            # container did; record it so a future scrape does not re-import.
            for alias in PERMALINK_URN.findall(item.get('permalink') or ''):
                if alias != urn:
                    archive.add_alias(alias, urn)
                    counts['aliases'] += 1

            for position, url in enumerate(item.get('images') or []):
                if not is_content_image(url):
                    continue
                media_id = archive.link_media(urn, url, 'image', position)
                archive.mark_media(media_id, media_status)
                counts['media'] += 1

    # ------------------------------------------------------- articles
    meta = {}
    listing = raw / 'articles.json'
    if listing.exists():
        for entry in json.loads(listing.read_text(encoding='utf-8')):
            meta[entry['url']] = entry

    bodies = raw / 'linkedin_articles.json'
    if bodies.exists():
        for url, art in json.loads(bodies.read_text(encoding='utf-8')).items():
            record = {
                'url': url,
                'slug': _slug(url),
                'title': art.get('title'),
                'date_raw': art.get('date'),
                'published_at': _parse_article_date(art.get('date', '')),
                'read_time': (meta.get(url) or {}).get('readTime'),
                'body': art.get('body'),
            }
            if archive.upsert_article(record, source_label):
                counts['articles_new'] += 1

    # ------------------------------------------------------- comments
    comments_file = raw / 'linkedin_comments.json'
    if comments_file.exists():
        for item in json.loads(comments_file.read_text(encoding='utf-8')):
            urn = item.get('urn')
            posted = urn_to_datetime(urn) if urn else None
            record = {
                'urn': urn,
                'header': item.get('header'),
                'post_author': item.get('postAuthor'),
                'post_time': item.get('postTime'),
                'post_text': item.get('postText'),
                'my_comment': item.get('myComment'),
                # LinkedIn exposes no comment timestamp; this is the parent
                # post's exact time, which is what the source archive used too.
                'commented_at': posted.isoformat() if posted else None,
            }
            if archive.upsert_comment(record, source_label):
                counts['comments_new'] += 1

    archive.conn.commit()
    if verbose:
        print(f"  posts:    {counts['posts_new']} new, {counts['posts_seen']} already present")
        print(f"  aliases:  {counts['aliases']} permalink URNs recorded")
        print(f"  media:    {counts['media']} URLs recorded as '{media_status}'")
        print(f"  articles: {counts['articles_new']} new")
        print(f"  comments: {counts['comments_new']} new")
    return counts


def import_legacy_export(archive, source_dir, source_label=None, verbose=True):
    """Import a post_NNNN/post.json export produced by this tool's older format.

    Unlike the browser-scraped archive, these exports downloaded the media, so
    the bytes on disk are ingested straight into the content-addressed store -
    the only surviving copy now that the source URLs have expired.
    """
    import mimetypes

    root = Path(source_dir).expanduser()
    label = source_label or f'legacy-{root.name}'
    counts = dict(posts_new=0, posts_seen=0, media_stored=0, media_missing=0)

    for post_json in sorted(root.glob('post_*/post.json')):
        item = json.loads(post_json.read_text(encoding='utf-8'))
        urn = item.get('urn')
        if not urn:
            continue
        text = item.get('text') or ''
        record = {
            'urn': urn,
            'author': item.get('author'),
            'text': text,
            'timestamp_raw': item.get('timestamp'),
            'is_own': True,
            'is_repost': False,
            'hashtags': extract_hashtags(text),
            'raw': item,
        }
        if archive.upsert_post(record, label):
            counts['posts_new'] += 1
        else:
            counts['posts_seen'] += 1

        for kind in ('images', 'videos'):
            singular = 'image' if kind == 'images' else 'video'
            for position, entry in enumerate(item.get(kind) or []):
                url = entry.get('url')
                if not url:
                    continue
                media_id = archive.link_media(urn, url, singular, position)
                current = archive.conn.execute(
                    'SELECT status FROM media WHERE id = ?', (media_id,)).fetchone()
                if current['status'] == 'stored':
                    continue
                local = post_json.parent / (entry.get('file') or '')
                if entry.get('file') and local.is_file():
                    content_type = mimetypes.guess_type(local.name)[0] or ''
                    archive.store_bytes(media_id, local.read_bytes(), content_type)
                    counts['media_stored'] += 1
                else:
                    archive.mark_media(media_id, 'expired')
                    counts['media_missing'] += 1

    archive.conn.commit()
    if verbose:
        print(f"  posts: {counts['posts_new']} new, {counts['posts_seen']} already present")
        print(f"  media: {counts['media_stored']} files ingested, "
              f"{counts['media_missing']} missing on disk")
    return counts


# --------------------------------------------------------------- media rescue

MEDIA_EXTENSIONS = {'.jpg': 'image', '.jpeg': 'image', '.png': 'image',
                    '.gif': 'image', '.webp': 'image',
                    '.mp4': 'video', '.mov': 'video', '.m4v': 'video'}

SWEDISH_MONTHS = {'januari': 1, 'februari': 2, 'mars': 3, 'april': 4, 'maj': 5,
                  'juni': 6, 'juli': 7, 'augusti': 8, 'september': 9,
                  'oktober': 10, 'november': 11, 'december': 12}


def import_media_folder(archive, media_dir, source_label='media-rescue', verbose=True):
    """Preserve a folder of media files whose originating export is lost.

    Files are hashed into the content store even when no post can be matched;
    losing the bytes is unrecoverable, losing the link is not.
    """
    root = Path(media_dir).expanduser()
    stored, skipped = 0, 0
    index = {}
    for path in sorted(root.iterdir()):
        kind = MEDIA_EXTENSIONS.get(path.suffix.lower()) if path.is_file() else None
        if not kind:
            skipped += 1
            continue
        media_id = archive.ingest_file(path, kind, source_label)
        index[path.name] = media_id
        stored += 1
    archive.conn.commit()
    if verbose:
        print(f'  ingested {stored} media file(s), skipped {skipped} non-media entries')
    return index


def _normalise(text):
    """Fold text down to comparable word content."""
    text = unicodedata.normalize('NFKD', text or '').lower()
    text = re.sub(r'https?://\S+', ' ', text)
    text = re.sub(r'[^a-z0-9åäö ]+', ' ', text)
    return re.sub(r'\s+', ' ', text).strip()


def _shingle_index(archive, size=4):
    index = {}
    for row in archive.conn.execute("SELECT urn, text FROM posts WHERE text != ''"):
        words = _normalise(row['text']).split()
        for i in range(len(words) - size):
            index.setdefault(' '.join(words[i:i + size]), set()).add(row['urn'])
    return index


def link_site_archive(archive, site_dir, media_index, min_votes=3, verbose=True):
    """Link rescued media to posts using a generated blog archive as the map.

    The blog's own dates and headlines were rewritten at import time, so the
    only reliable signal left is overlapping runs of words in the body text.
    """
    from bs4 import BeautifulSoup

    root = Path(site_dir).expanduser()
    pages = sorted(root.glob('*.html'))
    index = _shingle_index(archive)
    linked_posts, linked_media, unmatched = 0, 0, 0

    for page in pages:
        soup = BeautifulSoup(page.read_text(encoding='utf-8'), 'html.parser')
        for article in soup.find_all('article', class_='post'):
            files = [Path(el['src']).name for el in article.select('.media-item [src]')]
            files = [f for f in files if f in media_index]
            if not files:
                continue

            body = article.find('noscript')
            title = article.find(class_='post-title')
            urn = None
            for candidate in (body.get_text() if body else '',
                              title.get_text() if title else ''):
                words = _normalise(candidate).split()
                votes = {}
                for i in range(min(len(words) - 4, 150)):
                    for hit in index.get(' '.join(words[i:i + 4]), ()):
                        votes[hit] = votes.get(hit, 0) + 1
                if votes:
                    best, score = max(votes.items(), key=lambda kv: kv[1])
                    if score >= min_votes:
                        urn = best
                        break
            if not urn:
                unmatched += 1
                continue

            linked_posts += 1
            for position, name in enumerate(files):
                archive.attach_media(urn, media_index[name], position)
                linked_media += 1

    archive.conn.commit()
    if verbose:
        print(f'  linked {linked_media} file(s) to {linked_posts} post(s); '
              f'{unmatched} blog entries had media but no confident match')
    return linked_posts, linked_media
