-- door1.db schema, dumped from a freshly migrated database at alembic head 0003 (telegram_channels_door owns it).

CREATE TABLE alembic_version (
	version_num VARCHAR(32) NOT NULL, 
	CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)
);

CREATE TABLE entities (
	id INTEGER NOT NULL, 
	item_id VARCHAR(36) NOT NULL, 
	type VARCHAR(32) NOT NULL, 
	value TEXT NOT NULL, 
	raw TEXT, 
	context TEXT, 
	PRIMARY KEY (id), 
	FOREIGN KEY(item_id) REFERENCES items (id) ON DELETE CASCADE
);

CREATE TABLE fetch_runs (
	id INTEGER NOT NULL, 
	cycle_id VARCHAR(36) NOT NULL, 
	source_id INTEGER, 
	username VARCHAR(64), 
	mode VARCHAR(32) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	started_at DATETIME NOT NULL, 
	finished_at DATETIME, 
	pages_fetched INTEGER NOT NULL, 
	new_count INTEGER NOT NULL, 
	edited_count INTEGER NOT NULL, 
	unchanged_count INTEGER NOT NULL, 
	media_stored INTEGER NOT NULL, 
	errors JSON NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(source_id) REFERENCES sources (id)
);

CREATE TABLE items (
	id VARCHAR(36) NOT NULL, 
	gate VARCHAR(32) NOT NULL, 
	source_id INTEGER, 
	external_ref VARCHAR(255) NOT NULL, 
	post_id INTEGER, 
	url TEXT, 
	text TEXT NOT NULL, 
	text_html TEXT, 
	language_hint VARCHAR(16), 
	posted_at DATETIME, 
	fetched_at DATETIME NOT NULL, 
	last_seen_at DATETIME, 
	views INTEGER, 
	author_signature TEXT, 
	forwarded_from TEXT, 
	is_edited BOOLEAN NOT NULL, 
	content_hash VARCHAR(64) NOT NULL, 
	analysis_status VARCHAR(16) NOT NULL, 
	raw_meta JSON NOT NULL, deleted_at DATETIME, deleted_checked_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(source_id) REFERENCES sources (id), 
	CONSTRAINT uq_items_gate_external_ref UNIQUE (gate, external_ref)
);

CREATE TABLE media (
	id INTEGER NOT NULL, 
	item_id VARCHAR(36) NOT NULL, 
	type VARCHAR(16) NOT NULL, 
	original_url TEXT, 
	local_path TEXT, 
	sha256 VARCHAR(64), 
	mime VARCHAR(128), 
	size_bytes INTEGER, 
	width INTEGER, 
	height INTEGER, 
	duration_sec INTEGER, 
	position INTEGER NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	meta JSON NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(item_id) REFERENCES items (id) ON DELETE CASCADE
);

CREATE TABLE snapshots (
	id INTEGER NOT NULL, 
	item_id VARCHAR(36) NOT NULL, 
	version INTEGER NOT NULL, 
	html TEXT NOT NULL, 
	html_sha256 VARCHAR(64) NOT NULL, 
	captured_at DATETIME NOT NULL, 
	page_url TEXT NOT NULL, 
	page_path TEXT, 
	page_sha256 VARCHAR(64), 
	content_hash VARCHAR(64) NOT NULL, 
	state JSON NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(item_id) REFERENCES items (id) ON DELETE CASCADE, 
	CONSTRAINT uq_snapshots_item_version UNIQUE (item_id, version)
);

CREATE TABLE sources (
	id INTEGER NOT NULL, 
	platform VARCHAR(32) NOT NULL, 
	username VARCHAR(64) NOT NULL, 
	title TEXT, 
	subscribers INTEGER, 
	category VARCHAR(64), 
	is_active BOOLEAN NOT NULL, 
	status VARCHAR(32) NOT NULL, 
	last_error TEXT, 
	last_fetched_at DATETIME, 
	last_post_id INTEGER, 
	added_by VARCHAR(128), 
	added_at DATETIME NOT NULL, tier VARCHAR(16), 
	PRIMARY KEY (id), 
	CONSTRAINT uq_sources_platform_username UNIQUE (platform, username)
);

CREATE INDEX ix_entities_item ON entities (item_id);

CREATE INDEX ix_entities_type_value ON entities (type, value);

CREATE INDEX ix_fetch_runs_cycle ON fetch_runs (cycle_id);

CREATE INDEX ix_items_analysis_status ON items (analysis_status);

CREATE INDEX ix_items_source_post ON items (source_id, post_id);

CREATE INDEX ix_media_item ON media (item_id);

CREATE INDEX ix_media_sha256 ON media (sha256);
