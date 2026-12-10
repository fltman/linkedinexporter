"""Generate a format description for consumers of the archive.

The table and column lists are introspected from the live database, so this
cannot drift out of sync with the schema. Only the prose is authored here.
"""

from .util import now_iso

# Per-column meaning. Columns present in the database but absent here render
# with an empty description rather than being dropped, so a schema change shows
# up as a gap to fill instead of silently vanishing from the docs.
COLUMN_NOTES = {
    'posts': {
        'urn': 'Primary key. LinkedIn activity URN, e.g. `urn:li:activity:7452638769155026944`.',
        'activity_id': 'Numeric part of the URN. Sorts chronologically.',
        'posted_at': 'ISO8601 UTC. Decoded from the URN, so exact - not a guess.',
        'posted_at_source': "`urn` when decoded exactly, `estimated` if it ever falls back.",
        'author': 'Display name of the poster.',
        'text': 'Post body, whitespace-normalised, no HTML.',
        'timestamp_raw': 'What LinkedIn displayed, e.g. `11h •`. Kept for provenance.',
        'is_own': '1 if authored by the account owner.',
        'is_repost': '1 if the feed item was a reshare.',
        'header': 'Reshare banner text, e.g. `Anders Bjarby reposted this`.',
        'permalink': 'Canonical LinkedIn URL, when the source captured one.',
        'article_url': 'Linked Pulse article, if the post pointed at one.',
        'reactions_text': 'Reaction summary as displayed, e.g. `Björn and 36 others`.',
        'comments_text': 'Comment count as displayed, e.g. `4 comments`.',
        'source': 'Which import or run produced the row.',
        'raw': 'Original JSON from the source, for provenance.',
        'first_seen_at': 'When this archive first recorded the post.',
        'updated_at': 'When a later run widened the row.',
    },
    'media': {
        'id': 'Primary key.',
        'url': 'Remote URL, or `local:<filename>` for files rescued from a lost export.',
        'kind': '`image` or `video`.',
        'sha256': 'Content hash. NULL until the bytes are downloaded.',
        'local_path': 'Path under the media root, e.g. `image/ab/ab3f….jpg`. NULL until stored.',
        'bytes': 'File size.',
        'content_type': 'MIME type as served.',
        'status': '`stored` (bytes on disk), `expired` (URL dead), `failed`, `pending`.',
        'http_status': 'Last HTTP response code seen.',
        'source': 'Which import or run produced the row.',
        'first_seen_at': 'When the URL was first recorded.',
        'fetched_at': 'When the bytes were last fetched or the status last changed.',
    },
    'post_media': {
        'urn': 'FK to `posts.urn`.',
        'media_id': 'FK to `media.id`.',
        'position': 'Display order within the post.',
    },
    'hashtags': {'urn': 'FK to `posts.urn`.', 'tag': 'Lowercased, including the `#`.'},
    'articles': {
        'url': 'Primary key. LinkedIn Pulse URL.',
        'slug': 'Last path segment of the URL.',
        'title': 'Article headline.',
        'published_at': 'ISO date, parsed from `date_raw`.',
        'date_raw': 'Date as displayed, e.g. `April 10, 2026`.',
        'read_time': 'e.g. `4 min read`.',
        'body': 'Full article text.',
        'source': 'Which import produced the row.',
        'first_seen_at': 'When first recorded.',
        'updated_at': 'When a later import widened the row.',
    },
    'comments': {
        'id': 'Primary key.',
        'comment_key': 'sha256 of urn + comment text. LinkedIn exposes no comment id.',
        'urn': 'The post the comment sits on. May not exist in `posts` - often someone else\'s post.',
        'header': 'Context line, e.g. `Anders replied to X\'s comment on this`.',
        'post_author': 'Author of the parent post.',
        'post_time': 'Parent post timestamp as displayed.',
        'post_text': 'Parent post text, for context.',
        'my_comment': 'The comment text.',
        'commented_at': "The PARENT POST's exact time, not the comment's. LinkedIn does not expose comment timestamps.",
        'source': 'Which import produced the row.',
        'first_seen_at': 'When first recorded.',
    },
    'post_aliases': {
        'alias_urn': 'A secondary URN for the same post.',
        'urn': 'FK to `posts.urn`, the canonical row.',
    },
    'runs': {
        'id': 'Primary key.', 'started_at': 'Run start, UTC.', 'finished_at': 'Run end, UTC.',
        'mode': '`export` or `backfill`.', 'since': 'Cutoff applied, if any.',
        'posts_new': 'Posts inserted.', 'posts_seen': 'Posts already held.',
        'media_new': 'Media files stored.', 'media_failed': 'Media fetches that failed.',
        'status': '`ok`, `login-required`, `profile-locked`, `nothing-seen`, `interrupted`, `error`.',
        'notes': 'Why the run stopped.',
    },
}

TABLE_NOTES = {
    'posts': 'One row per post. The central table.',
    'media': 'One row per distinct media URL or rescued file.',
    'post_media': 'Which media belongs to which post, ordered.',
    'hashtags': 'Hashtags extracted from post text.',
    'articles': 'LinkedIn Pulse articles with full body. No URN - articles are not feed activities.',
    'comments': 'Comments written by the account owner.',
    'post_aliases': 'Secondary URNs. A post\'s permalink URN often differs from its feed container URN.',
    'runs': 'One row per scrape run.',
}

SKIP_TABLES = ('sqlite_',)


def _tables(conn):
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    for (name,) in rows:
        if name.startswith(SKIP_TABLES) or '_fts' in name:
            continue
        yield name


def generate(archive) -> str:
    conn = archive.conn
    stats = archive.stats()
    out = []
    w = out.append

    w('# LinkedIn Archive — format reference\n')
    w('Generated by `linkedin_exporter.py docs`. Regenerate after schema changes.\n')
    w(f'_Snapshot taken {now_iso()}._\n')

    w('## Layout\n')
    w('```')
    w(f'{archive.root}/')
    w('├── linkedin.db        SQLite: posts, articles, comments, media index, run log')
    w('├── media/             binaries, content-addressed')
    w('│   ├── image/ab/ab3f….jpg')
    w('│   └── video/7c/7c91….mp4')
    w('└── browser-profile/   Playwright session — contains live cookies, do not copy or commit')
    w('```\n')

    w('## Contents\n')
    w(f"| posts | articles | comments | media stored | media expired | range |")
    w('|---|---|---|---|---|---|')
    w(f"| {stats['posts']} ({stats['reposts']} reposts) | {stats['articles']} | "
      f"{stats['comments']} | {stats['media_stored']} ({stats['media_bytes'] / 1e9:.2f} GB) | "
      f"{stats['media_expired']} | {(stats['oldest'] or '')[:10]} .. {(stats['newest'] or '')[:10]} |\n")

    w('## Conventions that matter when consuming this\n')
    w('**Posts are keyed by URN, and dates are exact.** A LinkedIn activity id '
      'embeds its creation time in its high bits (`id >> 22` = epoch ms), so '
      '`posted_at` is derived arithmetically rather than parsed from relative '
      'labels like `"3mo"`. Sort and filter on it with confidence.\n')
    w('**A post can have two URNs.** The feed container URN and the canonical '
      'permalink URN differ for reshares and documents. Resolve any incoming URN '
      'through `post_aliases` before assuming it is absent:\n')
    w('```sql')
    w("SELECT COALESCE((SELECT urn FROM post_aliases WHERE alias_urn = :u), :u);")
    w('```\n')
    w('**Media may exist without bytes.** Check `media.status` before reading '
      '`local_path`. LinkedIn media URLs are signed and expire within weeks, so '
      'anything imported from a URL-only source is `expired` and has no file. '
      'Rows are content-addressed by sha256, so identical bytes are stored once '
      'and several posts may point at the same file.\n')
    w('**Media may exist without a post.** Files rescued from a lost export are '
      'preserved even when no post could be matched to them; they have a '
      '`local:` URL and no `post_media` row. Losing the bytes is unrecoverable, '
      'losing the link is not.\n')
    w('**`comments.commented_at` is the parent post\'s timestamp**, not the '
      'comment\'s — LinkedIn does not expose the latter. `comments.urn` frequently '
      'refers to other people\'s posts, which are not in `posts`.\n')
    w('**Rows are only ever widened.** A later scrape that truncates text will '
      'not overwrite a fuller copy captured earlier.\n')

    w('## Tables\n')
    for table in _tables(conn):
        note = TABLE_NOTES.get(table, '')
        count = conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
        w(f'### `{table}` — {count} rows\n')
        if note:
            w(f'{note}\n')
        w('| column | type | meaning |')
        w('|---|---|---|')
        for row in conn.execute(f'PRAGMA table_info({table})'):
            desc = COLUMN_NOTES.get(table, {}).get(row[1], '')
            w(f'| `{row[1]}` | {row[2] or "—"} | {desc} |')
        w('')

    w('### Full-text search\n')
    w('`posts_fts` (urn, text) and `articles_fts` (url, title, body) are FTS5 '
      'tables kept in sync by triggers, tokenised with '
      '`unicode61 remove_diacritics 2` — so `langre` matches `längre`.\n')

    w('## Recipes\n')
    w('A post with its media, in display order:\n')
    w('```sql')
    w("SELECT p.posted_at, p.text, m.kind, m.local_path, m.status")
    w("  FROM posts p")
    w("  LEFT JOIN post_media pm ON pm.urn = p.urn")
    w("  LEFT JOIN media m ON m.id = pm.media_id")
    w(" WHERE p.urn = :urn")
    w(" ORDER BY pm.position;")
    w('```\n')
    w('Everything with usable images, newest first:\n')
    w('```sql')
    w("SELECT DISTINCT p.urn, p.posted_at, p.text")
    w("  FROM posts p")
    w("  JOIN post_media pm ON pm.urn = p.urn")
    w("  JOIN media m ON m.id = pm.media_id")
    w(" WHERE m.status = 'stored' AND m.kind = 'image'")
    w(" ORDER BY p.posted_at DESC;")
    w('```\n')
    w('Full-text search:\n')
    w('```sql')
    w("SELECT p.posted_at, p.text FROM posts_fts f")
    w("  JOIN posts p ON p.urn = f.urn")
    w(" WHERE posts_fts MATCH 'ai AND sverige'")
    w(" ORDER BY p.posted_at DESC;")
    w('```\n')
    w('From Python — note the media root is a sibling of the database:\n')
    w('```python')
    w('import sqlite3')
    w('from pathlib import Path')
    w('')
    w(f'root = Path({str(archive.root)!r})')
    w("conn = sqlite3.connect(root / 'linkedin.db')")
    w('conn.row_factory = sqlite3.Row')
    w('')
    w("for row in conn.execute(\"\"\"")
    w("        SELECT p.posted_at, p.text, m.local_path")
    w("          FROM posts p")
    w("          JOIN post_media pm ON pm.urn = p.urn")
    w("          JOIN media m ON m.id = pm.media_id AND m.status = 'stored'")
    w("         ORDER BY p.posted_at DESC LIMIT 10\"\"\"):")
    w("    image = root / 'media' / row['local_path']")
    w("    print(row['posted_at'], image.exists(), row['text'][:60])")
    w('```\n')

    w('## Stability\n')
    w('Treat `posts.urn`, `media.sha256` and the `media/<kind>/<xx>/<sha>.<ext>` '
      'layout as stable identifiers. Row ids (`media.id`, `comments.id`) are local '
      'to this database and will differ if it is ever rebuilt from source.\n')
    return '\n'.join(out)
