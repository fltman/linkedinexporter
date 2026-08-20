"""SQLite archive for LinkedIn content, with a content-addressed media store."""

import hashlib
import json
import mimetypes
import sqlite3
from pathlib import Path
from typing import Dict, Iterable, Optional, Set

from .util import activity_id, now_iso, urn_to_datetime

SCHEMA_PATH = Path(__file__).with_name('schema.sql')

EXT_BY_TYPE = {
    'image/jpeg': '.jpg', 'image/png': '.png', 'image/gif': '.gif',
    'image/webp': '.webp', 'video/mp4': '.mp4', 'video/quicktime': '.mov',
    'application/vnd.apple.mpegurl': '.m3u8',
}


class Archive:
    """Opens (and creates on first use) the archive database and media store."""

    def __init__(self, root):
        self.root = Path(root).expanduser()
        self.root.mkdir(parents=True, exist_ok=True)
        self.media_root = self.root / 'media'
        self.media_root.mkdir(exist_ok=True)
        self.db_path = self.root / 'linkedin.db'
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA_PATH.read_text())
        self._migrate()
        self.conn.commit()

    def _migrate(self):
        """Add columns introduced after a database was first created."""
        columns = {row[1] for row in self.conn.execute('PRAGMA table_info(media)')}
        if 'source' not in columns:
            self.conn.execute('ALTER TABLE media ADD COLUMN source TEXT')

    def close(self):
        self.conn.commit()
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ---------------------------------------------------------------- posts

    def known_urns(self) -> Set[str]:
        """Every URN that identifies a post we hold, including aliases."""
        return ({r[0] for r in self.conn.execute('SELECT urn FROM posts')} |
                {r[0] for r in self.conn.execute('SELECT alias_urn FROM post_aliases')})

    def has_post(self, urn: str) -> bool:
        cur = self.conn.execute(
            'SELECT 1 FROM posts WHERE urn = ? '
            'UNION SELECT 1 FROM post_aliases WHERE alias_urn = ?', (urn, urn))
        return cur.fetchone() is not None

    def add_alias(self, alias_urn: str, urn: str):
        if alias_urn and alias_urn != urn:
            self.conn.execute(
                'INSERT OR IGNORE INTO post_aliases (alias_urn, urn) VALUES (?,?)',
                (alias_urn, urn))

    def upsert_post(self, post: Dict, source: str) -> bool:
        """Insert a post, or fill gaps in one we already have.

        Returns True when the post is new. Existing rows are never overwritten
        with emptier values - a later scrape that truncates text must not
        destroy a fuller copy captured earlier.
        """
        urn = post['urn']
        posted_at = post.get('posted_at')
        posted_at_source = post.get('posted_at_source')
        exact = urn_to_datetime(urn)
        if exact:
            posted_at = exact.isoformat()
            posted_at_source = 'urn'

        now = now_iso()
        existing = self.conn.execute(
            'SELECT * FROM posts WHERE urn = ?', (urn,)).fetchone()

        if existing is None:
            self.conn.execute(
                """INSERT INTO posts (urn, activity_id, posted_at, posted_at_source,
                       author, text, timestamp_raw, is_own, is_repost, header,
                       permalink, article_url, reactions_text, comments_text,
                       source, raw, first_seen_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (urn, activity_id(urn), posted_at, posted_at_source,
                 post.get('author'), post.get('text'), post.get('timestamp_raw'),
                 int(post.get('is_own', 1)), int(post.get('is_repost', 0)),
                 post.get('header'), post.get('permalink'), post.get('article_url'),
                 post.get('reactions_text'), post.get('comments_text'),
                 source, json.dumps(post.get('raw'), ensure_ascii=False) if post.get('raw') else None,
                 now, now))
            self._replace_hashtags(urn, post.get('hashtags') or [])
            return True

        # Only widen what we already hold.
        updates, params = {}, []
        for column, value in (
            ('author', post.get('author')), ('timestamp_raw', post.get('timestamp_raw')),
            ('header', post.get('header')), ('permalink', post.get('permalink')),
            ('article_url', post.get('article_url')),
            ('reactions_text', post.get('reactions_text')),
            ('comments_text', post.get('comments_text')),
            ('posted_at', posted_at), ('posted_at_source', posted_at_source),
        ):
            if value and not existing[column]:
                updates[column] = value

        new_text = post.get('text') or ''
        if len(new_text) > len(existing['text'] or ''):
            updates['text'] = new_text

        if updates:
            updates['updated_at'] = now
            cols = ', '.join(f'{c} = ?' for c in updates)
            params = list(updates.values()) + [urn]
            self.conn.execute(f'UPDATE posts SET {cols} WHERE urn = ?', params)
        if post.get('hashtags'):
            self._replace_hashtags(urn, post['hashtags'])
        return False

    def _replace_hashtags(self, urn: str, tags: Iterable[str]):
        self.conn.executemany(
            'INSERT OR IGNORE INTO hashtags (urn, tag) VALUES (?, ?)',
            [(urn, t) for t in tags])

    # ---------------------------------------------------------------- media

    def link_media(self, urn: str, url: str, kind: str, position: int = 0) -> int:
        """Register a media URL and attach it to a post. Returns the media id."""
        now = now_iso()
        self.conn.execute(
            """INSERT INTO media (url, kind, status, first_seen_at)
               VALUES (?, ?, 'pending', ?) ON CONFLICT(url) DO NOTHING""",
            (url, kind, now))
        media_id = self.conn.execute(
            'SELECT id FROM media WHERE url = ?', (url,)).fetchone()[0]
        self.conn.execute(
            """INSERT INTO post_media (urn, media_id, position) VALUES (?,?,?)
               ON CONFLICT(urn, media_id) DO NOTHING""",
            (urn, media_id, position))
        return media_id

    def store_bytes(self, media_id: int, content: bytes, content_type: str = '') -> str:
        """Write bytes into the content-addressed store, deduping by hash."""
        digest = hashlib.sha256(content).hexdigest()
        row = self.conn.execute('SELECT kind FROM media WHERE id = ?', (media_id,)).fetchone()
        kind = (row['kind'] if row else 'image') or 'image'
        ext = EXT_BY_TYPE.get((content_type or '').split(';')[0].strip())
        if not ext:
            ext = mimetypes.guess_extension(content_type.split(';')[0].strip()) if content_type else None
        if not ext:
            ext = '.mp4' if kind == 'video' else '.jpg'

        rel = Path(kind) / digest[:2] / f'{digest}{ext}'
        dest = self.media_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            dest.write_bytes(content)

        self.conn.execute(
            """UPDATE media SET sha256 = ?, local_path = ?, bytes = ?, content_type = ?,
                   status = 'stored', http_status = 200, fetched_at = ?
               WHERE id = ?""",
            (digest, str(rel), len(content), content_type, now_iso(), media_id))
        return str(rel)

    def ingest_file(self, path, kind: str, source: str, url_key: Optional[str] = None) -> int:
        """Take a local media file into the store, keyed by a synthetic URL.

        Used for media recovered from earlier exports whose remote URLs are
        gone. The bytes are the only surviving copy, so they are preserved even
        when no post can be matched to them.
        """
        path = Path(path)
        url = url_key or f'local:{path.name}'
        now = now_iso()
        self.conn.execute(
            """INSERT INTO media (url, kind, status, source, first_seen_at)
                   VALUES (?, ?, 'pending', ?, ?) ON CONFLICT(url) DO NOTHING""",
            (url, kind, source, now))
        row = self.conn.execute(
            'SELECT id, status FROM media WHERE url = ?', (url,)).fetchone()
        if row['status'] != 'stored':
            content_type = mimetypes.guess_type(path.name)[0] or ''
            self.store_bytes(row['id'], path.read_bytes(), content_type)
            self.conn.execute('UPDATE media SET source = ? WHERE id = ?',
                              (source, row['id']))
        return row['id']

    def attach_media(self, urn: str, media_id: int, position: int = 0):
        self.conn.execute(
            """INSERT INTO post_media (urn, media_id, position) VALUES (?,?,?)
               ON CONFLICT(urn, media_id) DO NOTHING""", (urn, media_id, position))

    def mark_media(self, media_id: int, status: str, http_status: Optional[int] = None):
        self.conn.execute(
            'UPDATE media SET status = ?, http_status = ?, fetched_at = ? WHERE id = ?',
            (status, http_status, now_iso(), media_id))

    def pending_media(self, limit: Optional[int] = None):
        sql = "SELECT * FROM media WHERE status = 'pending' ORDER BY id"
        if limit:
            sql += f' LIMIT {int(limit)}'
        return self.conn.execute(sql).fetchall()

    # ------------------------------------------------------- articles/comments

    def upsert_article(self, art: Dict, source: str) -> bool:
        now = now_iso()
        exists = self.conn.execute(
            'SELECT body FROM articles WHERE url = ?', (art['url'],)).fetchone()
        if exists is None:
            self.conn.execute(
                """INSERT INTO articles (url, slug, title, published_at, date_raw,
                       read_time, body, source, first_seen_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (art['url'], art.get('slug'), art.get('title'), art.get('published_at'),
                 art.get('date_raw'), art.get('read_time'), art.get('body'),
                 source, now, now))
            return True
        if len(art.get('body') or '') > len(exists['body'] or ''):
            self.conn.execute(
                'UPDATE articles SET body = ?, updated_at = ? WHERE url = ?',
                (art['body'], now, art['url']))
        return False

    def upsert_comment(self, comment: Dict, source: str) -> bool:
        key = hashlib.sha256(
            f"{comment.get('urn','')}|{comment.get('my_comment','')}".encode()
        ).hexdigest()
        cur = self.conn.execute(
            """INSERT INTO comments (comment_key, urn, header, post_author, post_time,
                   post_text, my_comment, commented_at, source, first_seen_at)
               VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(comment_key) DO NOTHING""",
            (key, comment.get('urn'), comment.get('header'), comment.get('post_author'),
             comment.get('post_time'), comment.get('post_text'), comment.get('my_comment'),
             comment.get('commented_at'), source, now_iso()))
        return cur.rowcount > 0

    # ----------------------------------------------------------------- runs

    def start_run(self, mode: str, since: Optional[str] = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO runs (started_at, mode, since, status) VALUES (?,?,?,'running')",
            (now_iso(), mode, since))
        self.conn.commit()
        return cur.lastrowid

    def finish_run(self, run_id: int, status: str, notes: str = '', **counts):
        fields = ', '.join(f'{k} = ?' for k in counts)
        sql = 'UPDATE runs SET finished_at = ?, status = ?, notes = ?'
        params = [now_iso(), status, notes]
        if fields:
            sql += ', ' + fields
            params += list(counts.values())
        self.conn.execute(sql + ' WHERE id = ?', params + [run_id])
        self.conn.commit()

    def last_post_datetime(self):
        row = self.conn.execute(
            'SELECT posted_at FROM posts WHERE posted_at IS NOT NULL '
            'ORDER BY posted_at DESC LIMIT 1').fetchone()
        return row[0] if row else None

    def stats(self) -> Dict:
        q = lambda sql: self.conn.execute(sql).fetchone()[0]
        return {
            'posts': q('SELECT COUNT(*) FROM posts'),
            'reposts': q('SELECT COUNT(*) FROM posts WHERE is_repost = 1'),
            'articles': q('SELECT COUNT(*) FROM articles'),
            'comments': q('SELECT COUNT(*) FROM comments'),
            'media_total': q('SELECT COUNT(*) FROM media'),
            'media_stored': q("SELECT COUNT(*) FROM media WHERE status = 'stored'"),
            'media_expired': q("SELECT COUNT(*) FROM media WHERE status = 'expired'"),
            'media_pending': q("SELECT COUNT(*) FROM media WHERE status = 'pending'"),
            'media_bytes': q('SELECT COALESCE(SUM(bytes), 0) FROM media') or 0,
            'oldest': q('SELECT MIN(posted_at) FROM posts'),
            'newest': q('SELECT MAX(posted_at) FROM posts'),
        }
