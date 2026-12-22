CREATE TABLE IF NOT EXISTS facts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  type TEXT NOT NULL CHECK (type IN ('user','preference','project','device','reference')),
  scope TEXT NOT NULL DEFAULT 'personal' CHECK (scope IN ('personal','work')),
  name TEXT NOT NULL,
  description TEXT NOT NULL,
  body TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT '',
  created TEXT NOT NULL,
  updated TEXT NOT NULL,
  superseded_by INTEGER REFERENCES facts(id) ON DELETE SET NULL,
  active INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS facts_active_scope_name ON facts(scope, name) WHERE active = 1;
CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(
  name, description, body, content='facts', content_rowid='id', tokenize='porter unicode61');
CREATE TRIGGER IF NOT EXISTS facts_ai AFTER INSERT ON facts BEGIN
  INSERT INTO facts_fts(rowid, name, description, body)
  VALUES (new.id, new.name, new.description, new.body);
END;
CREATE TRIGGER IF NOT EXISTS facts_ad AFTER DELETE ON facts BEGIN
  INSERT INTO facts_fts(facts_fts, rowid, name, description, body)
  VALUES ('delete', old.id, old.name, old.description, old.body);
END;
CREATE TRIGGER IF NOT EXISTS facts_au AFTER UPDATE ON facts BEGIN
  INSERT INTO facts_fts(facts_fts, rowid, name, description, body)
  VALUES ('delete', old.id, old.name, old.description, old.body);
  INSERT INTO facts_fts(rowid, name, description, body)
  VALUES (new.id, new.name, new.description, new.body);
END;
CREATE TABLE IF NOT EXISTS episodes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT 'personal' CHECK (scope IN ('personal','work')),
  origin TEXT NOT NULL,
  said TEXT NOT NULL,
  reply TEXT NOT NULL,
  actions TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS episodes_ts ON episodes(ts);
CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(
  said, reply, content='episodes', content_rowid='id', tokenize='porter unicode61');
CREATE TRIGGER IF NOT EXISTS episodes_ai AFTER INSERT ON episodes BEGIN
  INSERT INTO episodes_fts(rowid, said, reply) VALUES (new.id, new.said, new.reply);
END;
CREATE TRIGGER IF NOT EXISTS episodes_ad AFTER DELETE ON episodes BEGIN
  INSERT INTO episodes_fts(episodes_fts, rowid, said, reply)
  VALUES ('delete', old.id, old.said, old.reply);
END;
CREATE TABLE IF NOT EXISTS daily_summaries (
  date TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT 'personal' CHECK (scope IN ('personal','work')),
  summary TEXT NOT NULL,
  created TEXT NOT NULL,
  episodes INTEGER NOT NULL DEFAULT 0,
  model TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (date, scope)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
