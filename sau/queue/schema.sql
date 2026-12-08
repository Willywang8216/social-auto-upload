-- SAU rewrite schema (M0). Ten tables replace the 37 workspace-scoped ones.
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS account (
  id            INTEGER PRIMARY KEY,
  platform      TEXT NOT NULL,
  name          TEXT NOT NULL,
  config_json   TEXT NOT NULL DEFAULT '{}',
  enabled       INTEGER NOT NULL DEFAULT 1,
  UNIQUE (platform, name)
);

CREATE TABLE IF NOT EXISTS media_object (
  sha256        TEXT PRIMARY KEY
                CHECK (length(sha256) = 64 AND sha256 GLOB '[0-9a-f]*'),
  size_bytes    INTEGER NOT NULL CHECK (size_bytes > 0),
  mime          TEXT NOT NULL,
  storage_key   TEXT NOT NULL,
  created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS content (
  id            INTEGER PRIMARY KEY,
  campaign_id   INTEGER,
  language      TEXT NOT NULL CHECK (language IN ('zh-Hant', 'en')),
  rating        TEXT NOT NULL CHECK (rating IN ('sfw', 'nsfw')),
  message       TEXT NOT NULL,
  title         TEXT,
  alt_text      TEXT,
  created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS content_media (
  content_id    INTEGER NOT NULL REFERENCES content(id) ON DELETE CASCADE,
  position      INTEGER NOT NULL,
  sha256        TEXT NOT NULL REFERENCES media_object(sha256),
  role          TEXT NOT NULL DEFAULT 'primary',
  PRIMARY KEY (content_id, position)
);

CREATE TABLE IF NOT EXISTS destination (
  id                 INTEGER PRIMARY KEY,
  platform           TEXT NOT NULL,
  account_id         INTEGER NOT NULL REFERENCES account(id),
  route              TEXT NOT NULL DEFAULT 'native' CHECK (route IN ('native', 'legacy')),
  audience_language  TEXT,
  enabled            INTEGER NOT NULL DEFAULT 1,
  UNIQUE (platform, account_id, route)
);

CREATE TABLE IF NOT EXISTS publication (
  id            INTEGER PRIMARY KEY,
  content_id    INTEGER NOT NULL REFERENCES content(id),
  destination_id INTEGER NOT NULL REFERENCES destination(id),
  state         TEXT NOT NULL DEFAULT 'admitted'
                CHECK (state IN ('admitted','scheduled','claimed','submitting','submitted',
                                 'delivered','failed','blocked','cancelled','needs_review')),
  due_at        TEXT NOT NULL,
  attempts      INTEGER NOT NULL DEFAULT 0,
  lease_owner   TEXT,
  lease_token   TEXT,
  lease_until   TEXT,
  failure_kind  TEXT CHECK (failure_kind IN
                 ('auth','config','quota','rate','missing','integrity',
                  'identity','policy','transport','unknown')),
  failure_detail TEXT,
  receipt_json  TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL,
  UNIQUE (content_id, destination_id)
);

CREATE INDEX IF NOT EXISTS publication_due
  ON publication(state, due_at) WHERE state IN ('scheduled', 'claimed');

CREATE TABLE IF NOT EXISTS attempt (
  id             INTEGER PRIMARY KEY,
  publication_id INTEGER NOT NULL REFERENCES publication(id),
  started_at     TEXT NOT NULL,
  finished_at    TEXT,
  outcome        TEXT,
  failure_kind   TEXT CHECK (failure_kind IN
                  ('auth','config','quota','rate','missing','integrity',
                   'identity','policy','transport','unknown')),
  detail         TEXT,
  submission_id  TEXT,
  receipt_json   TEXT
);

CREATE TABLE IF NOT EXISTS credential (
  id             INTEGER PRIMARY KEY,
  provider       TEXT NOT NULL,
  principal      TEXT NOT NULL,
  access_token   TEXT,
  refresh_token  TEXT,
  expires_at     TEXT,
  scopes         TEXT,
  status         TEXT NOT NULL DEFAULT 'unknown'
                 CHECK (status IN ('ok','expiring','invalid','unverified','unknown')),
  last_ok_at     TEXT,
  last_error     TEXT,
  UNIQUE (provider, principal)
);

CREATE TABLE IF NOT EXISTS admission (
  id             INTEGER PRIMARY KEY,
  content_id     INTEGER,
  destination_id INTEGER,
  accepted       INTEGER NOT NULL,
  reason         TEXT,
  detail         TEXT,
  at             TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS incident (
  id            INTEGER PRIMARY KEY,
  scope         TEXT NOT NULL,
  kind          TEXT NOT NULL,
  opened_at     TEXT NOT NULL,
  closed_at     TEXT,
  notified_at   TEXT,
  detail        TEXT
);

CREATE TABLE IF NOT EXISTS schedule_audit (
  id             INTEGER PRIMARY KEY,
  at             TEXT NOT NULL,
  action         TEXT NOT NULL,
  publication_id INTEGER,
  detail         TEXT
);

-- Terminal states never move again.
CREATE TRIGGER IF NOT EXISTS publication_terminal_guard
BEFORE UPDATE OF state ON publication
WHEN OLD.state IN ('delivered', 'failed', 'cancelled')
     AND NEW.state <> OLD.state
BEGIN
  SELECT RAISE(ABORT, 'terminal publication state cannot change');
END;

-- A state may only change to a state the machine allows.
CREATE TRIGGER IF NOT EXISTS publication_transition_guard
BEFORE UPDATE OF state ON publication
WHEN NEW.state <> OLD.state
     AND (OLD.state, NEW.state) NOT IN (
       ('admitted','scheduled'), ('admitted','blocked'),
       ('scheduled','claimed'), ('scheduled','cancelled'), ('scheduled','needs_review'),
       ('claimed','submitting'), ('claimed','failed'), ('claimed','needs_review'),
       ('claimed','blocked'), ('claimed','scheduled'),
       ('submitting','submitted'), ('submitting','failed'),
       ('submitting','needs_review'), ('submitting','cancelled'),
       ('submitted','delivered'), ('submitted','failed'), ('submitted','needs_review'),
       ('blocked','scheduled'),
       ('needs_review','delivered'), ('needs_review','failed'),
       ('needs_review','cancelled')
     )
BEGIN
  SELECT RAISE(ABORT, 'illegal publication transition');
END;

-- A publication must be created through admission, never already finished.
CREATE TRIGGER IF NOT EXISTS publication_insert_guard
BEFORE INSERT ON publication
WHEN NEW.state IN ('delivered', 'failed', 'blocked', 'cancelled')
BEGIN
  SELECT RAISE(ABORT, 'publication must enter through admitted');
END;

-- Belt and braces for the ban rule: the DB refuses to claim nudity for a
-- platform that forbids it, whatever the Python caller believes.
CREATE TRIGGER IF NOT EXISTS publication_nsfw_claim_guard
BEFORE UPDATE OF state ON publication
WHEN NEW.state = 'claimed'
     AND (SELECT rating FROM content WHERE id = NEW.content_id) = 'nsfw'
     AND lower((SELECT platform FROM destination WHERE id = NEW.destination_id))
         IN ('instagram','facebook','threads','youtube','tiktok')
BEGIN
  SELECT RAISE(ABORT, 'nsfw cannot be claimed for a restricted platform');
END;

-- One open incident per scope and kind: this is what "one alert per incident"
-- means at the storage layer.
CREATE UNIQUE INDEX IF NOT EXISTS incident_open_unique
  ON incident(scope, kind) WHERE closed_at IS NULL;
