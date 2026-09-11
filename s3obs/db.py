import json
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Lock

SCHEMA = """
CREATE TABLE IF NOT EXISTS candidates (
 id TEXT PRIMARY KEY, target TEXT NOT NULL, ra REAL NOT NULL, dec REAL NOT NULL,
 magnitude REAL NOT NULL, snr REAL NOT NULL, score INTEGER NOT NULL,
 status TEXT NOT NULL, kind TEXT NOT NULL, detected_at TEXT NOT NULL,
 reason TEXT NOT NULL, checks TEXT NOT NULL, image_before TEXT, image_after TEXT
);
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, level TEXT NOT NULL,
 title TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS missions (
 id INTEGER PRIMARY KEY AUTOINCREMENT, target TEXT NOT NULL, ra REAL NOT NULL, dec REAL NOT NULL,
 exposure INTEGER NOT NULL, frames INTEGER NOT NULL, status TEXT NOT NULL,
 started_at TEXT NOT NULL, finished_at TEXT, error TEXT
);
CREATE TABLE IF NOT EXISTS known_objects (
 id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, kind TEXT NOT NULL,
 ra REAL NOT NULL, dec REAL NOT NULL, match_radius_arcsec REAL NOT NULL, source TEXT NOT NULL,
 catalog_magnitude REAL, catalog_magnitude_error REAL, photometric_band TEXT
);
CREATE INDEX IF NOT EXISTS known_objects_dec ON known_objects(dec);
CREATE TABLE IF NOT EXISTS catalog_syncs (
 id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, status TEXT NOT NULL,
 started_at TEXT NOT NULL, finished_at TEXT, imported INTEGER NOT NULL DEFAULT 0, error TEXT
);
CREATE TABLE IF NOT EXISTS captures (
 id INTEGER PRIMARY KEY AUTOINCREMENT, device INTEGER NOT NULL, target TEXT,
 remote_path TEXT NOT NULL UNIQUE, local_path TEXT NOT NULL, preview_path TEXT NOT NULL,
 bytes INTEGER NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL,
 channels INTEGER NOT NULL, bitpix INTEGER NOT NULL, captured_at TEXT NOT NULL,
 header TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS comparisons (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 science_capture_id INTEGER NOT NULL REFERENCES captures(id),
 reference_capture_id INTEGER NOT NULL REFERENCES captures(id),
 preview_path TEXT NOT NULL, created_at TEXT NOT NULL, metrics TEXT NOT NULL,
 UNIQUE(science_capture_id, reference_capture_id)
);
CREATE TABLE IF NOT EXISTS capture_references (
 target TEXT PRIMARY KEY, capture_id INTEGER NOT NULL REFERENCES captures(id),
 created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tns_report_metadata (
 candidate_id TEXT PRIMARY KEY REFERENCES candidates(id),
 data TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS photometry_measurements (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 candidate_id TEXT NOT NULL REFERENCES candidates(id),
 capture_id INTEGER NOT NULL REFERENCES captures(id),
 measured_at TEXT NOT NULL, result TEXT NOT NULL,
 UNIQUE(candidate_id,capture_id)
);
CREATE TABLE IF NOT EXISTS nondetection_measurements (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 candidate_id TEXT NOT NULL UNIQUE REFERENCES candidates(id),
 capture_id INTEGER NOT NULL REFERENCES captures(id),
 measured_at TEXT NOT NULL, result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mpc_checks (
 candidate_id TEXT PRIMARY KEY REFERENCES candidates(id),
 checked_at TEXT NOT NULL, observation_time_utc TEXT NOT NULL,
 observatory_code TEXT NOT NULL, radius_arcmin REAL NOT NULL,
 limiting_magnitude REAL NOT NULL, result_status TEXT NOT NULL,
 matches TEXT NOT NULL, notes TEXT NOT NULL, request TEXT NOT NULL
);
"""

class Store:
    def __init__(self, path="data/s3obs.db"):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path, self.lock = path, Lock()
        with closing(self.connect()) as db:
            db.executescript(SCHEMA)
            columns={row[1] for row in db.execute("PRAGMA table_info(known_objects)")}
            if "catalog_magnitude" not in columns:
                db.execute("ALTER TABLE known_objects ADD COLUMN catalog_magnitude REAL")
            if "photometric_band" not in columns:
                db.execute("ALTER TABLE known_objects ADD COLUMN photometric_band TEXT")
            if "catalog_magnitude_error" not in columns:
                db.execute("ALTER TABLE known_objects ADD COLUMN catalog_magnitude_error REAL")

    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    def execute(self, sql, params=()):
        with self.lock, closing(self.connect()) as db:
            cur = db.execute(sql, params); db.commit(); return cur.lastrowid

    def all(self, sql, params=()):
        with closing(self.connect()) as db:
            return [dict(r) for r in db.execute(sql, params)]

    def candidate(self, candidate_id):
        rows = self.all("SELECT * FROM candidates WHERE id=?", (candidate_id,))
        if not rows: return None
        row = rows[0]; row["checks"] = json.loads(row["checks"]); return row
