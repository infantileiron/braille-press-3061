VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    sequence INTEGER NOT NULL CHECK(sequence > 0),
    body TEXT NOT NULL,
    withdrawn INTEGER NOT NULL CHECK(withdrawn IN (0,1))
);
CREATE TABLE IF NOT EXISTS changes (
    change_no INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    body TEXT NOT NULL,
    withdrawn INTEGER NOT NULL,
    UNIQUE (document_id, sequence)
);
CREATE TABLE IF NOT EXISTS policies (
    revision INTEGER PRIMARY KEY AUTOINCREMENT,
    body TEXT NOT NULL,
    author TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS releases (
    generation INTEGER PRIMARY KEY AUTOINCREMENT,
    revision INTEGER NOT NULL REFERENCES policies(revision),
    parent INTEGER REFERENCES releases(generation),
    high_water INTEGER NOT NULL,
    checksum TEXT NOT NULL,
    reason TEXT NOT NULL,
    actor TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS release_documents (
    generation INTEGER NOT NULL REFERENCES releases(generation),
    document_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (generation, document_id)
);
CREATE TABLE IF NOT EXISTS postings (
    generation INTEGER NOT NULL REFERENCES releases(generation),
    term TEXT NOT NULL,
    document_id TEXT NOT NULL,
    frequency INTEGER NOT NULL,
    PRIMARY KEY (generation, term, document_id)
);
CREATE TABLE IF NOT EXISTS live (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    generation INTEGER NOT NULL REFERENCES releases(generation)
);
CREATE TABLE IF NOT EXISTS journal (
    event INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    generation INTEGER,
    details TEXT NOT NULL,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS requests (
    actor TEXT NOT NULL,
    key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    response TEXT NOT NULL,
    PRIMARY KEY (actor, key)
);
CREATE TABLE IF NOT EXISTS impressions (
    id TEXT PRIMARY KEY,
    actor TEXT NOT NULL,
    generation INTEGER NOT NULL,
    ids TEXT NOT NULL,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS responses (
    impression TEXT NOT NULL REFERENCES impressions(id) ON DELETE CASCADE,
    item TEXT NOT NULL,
    event TEXT NOT NULL,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (impression, item, event)
);
CREATE INDEX IF NOT EXISTS changes_by_document ON changes(document_id, change_no DESC);
CREATE INDEX IF NOT EXISTS impression_actor ON impressions(actor, generation);
CREATE INDEX IF NOT EXISTS journal_generation ON journal(generation, event DESC);
CREATE TABLE IF NOT EXISTS review_batches (
    batch_id TEXT PRIMARY KEY,
    month TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    payload TEXT NOT NULL,
    page_count INTEGER NOT NULL CHECK(page_count>=0),
    vendor_count INTEGER NOT NULL CHECK(vendor_count>=0),
    actor TEXT NOT NULL,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS review_entries (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
    month TEXT NOT NULL,
    batch_id TEXT NOT NULL REFERENCES review_batches(batch_id),
    seq INTEGER NOT NULL,
    vendor_id TEXT NOT NULL,
    pages INTEGER NOT NULL CHECK(pages>0),
    fulfilled INTEGER NOT NULL CHECK(fulfilled>=0 AND fulfilled<=pages),
    equipment TEXT,
    UNIQUE(batch_id, seq)
);
CREATE INDEX IF NOT EXISTS review_entries_month_vendor ON review_entries(month, vendor_id);
CREATE INDEX IF NOT EXISTS review_entries_batch ON review_entries(batch_id);
CREATE TABLE IF NOT EXISTS renewal_releases (
    version INTEGER PRIMARY KEY AUTOINCREMENT,
    month TEXT NOT NULL,
    parent INTEGER REFERENCES renewal_releases(version),
    checksum TEXT NOT NULL,
    policy TEXT NOT NULL,
    item_count INTEGER NOT NULL,
    total_pages INTEGER NOT NULL,
    total_fulfilled INTEGER NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT 'month-end',
    handed_at TEXT,
    handed_by TEXT,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS renewal_items (
    version INTEGER NOT NULL REFERENCES renewal_releases(version),
    rank INTEGER NOT NULL,
    vendor_id TEXT NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (version, vendor_id)
);
CREATE TABLE IF NOT EXISTS renewal_live (
    month TEXT PRIMARY KEY,
    version INTEGER NOT NULL REFERENCES renewal_releases(version)
);
CREATE INDEX IF NOT EXISTS renewal_releases_month ON renewal_releases(month, version DESC);
"""
