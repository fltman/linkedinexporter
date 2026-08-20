-- LinkedIn personal archive schema.
-- Text and metadata live here; binaries live in the content-addressed media store
-- on disk and are referenced by the `media` table.

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS posts (
    urn              TEXT PRIMARY KEY,
    activity_id      INTEGER,          -- numeric part of the URN, for stable ordering
    posted_at        TEXT,             -- ISO8601 UTC
    posted_at_source TEXT,             -- 'urn' (exact) or 'estimated' (relative timestamp)
    author           TEXT,
    text             TEXT,
    timestamp_raw    TEXT,             -- as LinkedIn displayed it, e.g. '11h •'
    is_own           INTEGER DEFAULT 1,
    is_repost        INTEGER DEFAULT 0,
    header           TEXT,             -- e.g. 'Anders Bjarby reposted this'
    permalink        TEXT,
    article_url      TEXT,
    reactions_text   TEXT,
    comments_text    TEXT,
    source           TEXT,             -- which run/import produced this row
    raw              TEXT,             -- original JSON, kept for provenance
    first_seen_at    TEXT,
    updated_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_posts_posted_at ON posts(posted_at DESC);
CREATE INDEX IF NOT EXISTS idx_posts_activity  ON posts(activity_id DESC);

-- One row per distinct remote URL. sha256/local_path stay NULL until bytes land.
CREATE TABLE IF NOT EXISTS media (
    id            INTEGER PRIMARY KEY,
    url           TEXT UNIQUE NOT NULL,
    kind          TEXT,               -- 'image' | 'video'
    sha256        TEXT,               -- content hash once downloaded
    local_path    TEXT,               -- relative to the media root
    bytes         INTEGER,
    content_type  TEXT,
    status        TEXT DEFAULT 'pending',  -- pending | stored | expired | failed
    http_status   INTEGER,
    source        TEXT,               -- which import/run produced this row
    first_seen_at TEXT,
    fetched_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_media_status ON media(status);
CREATE INDEX IF NOT EXISTS idx_media_sha    ON media(sha256);

CREATE TABLE IF NOT EXISTS post_media (
    urn      TEXT NOT NULL REFERENCES posts(urn) ON DELETE CASCADE,
    media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
    position INTEGER DEFAULT 0,
    PRIMARY KEY (urn, media_id)
);

CREATE TABLE IF NOT EXISTS hashtags (
    urn TEXT NOT NULL REFERENCES posts(urn) ON DELETE CASCADE,
    tag TEXT NOT NULL,
    PRIMARY KEY (urn, tag)
);
CREATE INDEX IF NOT EXISTS idx_hashtags_tag ON hashtags(tag);

CREATE TABLE IF NOT EXISTS articles (
    url           TEXT PRIMARY KEY,
    slug          TEXT,
    title         TEXT,
    published_at  TEXT,              -- ISO date
    date_raw      TEXT,              -- 'April 10, 2026'
    read_time     TEXT,
    body          TEXT,
    source        TEXT,
    first_seen_at TEXT,
    updated_at    TEXT
);

-- Comments I wrote. LinkedIn gives no stable comment id, so we hash the content.
CREATE TABLE IF NOT EXISTS comments (
    id            INTEGER PRIMARY KEY,
    comment_key   TEXT UNIQUE NOT NULL,   -- sha256(urn + my_comment)
    urn           TEXT,                   -- post the comment sits on
    header        TEXT,
    post_author   TEXT,
    post_time     TEXT,
    post_text     TEXT,
    my_comment    TEXT,
    commented_at  TEXT,
    source        TEXT,
    first_seen_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_comments_urn ON comments(urn);

CREATE TABLE IF NOT EXISTS runs (
    id           INTEGER PRIMARY KEY,
    started_at   TEXT,
    finished_at  TEXT,
    mode         TEXT,
    since        TEXT,
    posts_new    INTEGER DEFAULT 0,
    posts_seen   INTEGER DEFAULT 0,
    media_new    INTEGER DEFAULT 0,
    media_failed INTEGER DEFAULT 0,
    status       TEXT,
    notes        TEXT
);

-- Full-text search over posts and articles.
CREATE VIRTUAL TABLE IF NOT EXISTS posts_fts USING fts5(
    urn UNINDEXED, text, tokenize='unicode61 remove_diacritics 2');
CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts USING fts5(
    url UNINDEXED, title, body, tokenize='unicode61 remove_diacritics 2');

CREATE TRIGGER IF NOT EXISTS posts_ai AFTER INSERT ON posts BEGIN
    INSERT INTO posts_fts(urn, text) VALUES (new.urn, new.text);
END;
CREATE TRIGGER IF NOT EXISTS posts_ad AFTER DELETE ON posts BEGIN
    DELETE FROM posts_fts WHERE urn = old.urn;
END;
CREATE TRIGGER IF NOT EXISTS posts_au AFTER UPDATE OF text ON posts BEGIN
    DELETE FROM posts_fts WHERE urn = old.urn;
    INSERT INTO posts_fts(urn, text) VALUES (new.urn, new.text);
END;

CREATE TRIGGER IF NOT EXISTS articles_ai AFTER INSERT ON articles BEGIN
    INSERT INTO articles_fts(url, title, body) VALUES (new.url, new.title, new.body);
END;
CREATE TRIGGER IF NOT EXISTS articles_ad AFTER DELETE ON articles BEGIN
    DELETE FROM articles_fts WHERE url = old.url;
END;
CREATE TRIGGER IF NOT EXISTS articles_au AFTER UPDATE OF title, body ON articles BEGIN
    DELETE FROM articles_fts WHERE url = old.url;
    INSERT INTO articles_fts(url, title, body) VALUES (new.url, new.title, new.body);
END;

-- A post can surface under more than one activity URN (the feed container URN
-- and the canonical permalink URN differ for reshares and documents). Aliases
-- let dedup match either one.
CREATE TABLE IF NOT EXISTS post_aliases (
    alias_urn TEXT PRIMARY KEY,
    urn       TEXT NOT NULL REFERENCES posts(urn) ON DELETE CASCADE
);
