import json
import sqlite3
from contextlib import contextmanager

from .exact import encode

CURRENT = ('blade_states','yaw_positions','cable_states','oil_circuits','bearing_states')
FRAMES = ('rotor_frames','yaw_frames','drive_frames')
SUPPORT_TABLES = ('supports','support_states')
TABLES = ('scenarios','wind_observations',*CURRENT,*FRAMES,'incidents','receipts',*SUPPORT_TABLES)
SCHEMA_VERSION = 2


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    @contextmanager
    def transaction(self, write=True):
        self.db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def check(self):
        version = self.db.execute('PRAGMA user_version').fetchone()[0]
        if version not in (1, SCHEMA_VERSION):
            raise sqlite3.DatabaseError(f'unknown or uninitialized schema version {version}')

    def init(self):
        with self.transaction():
            version = self.db.execute('PRAGMA user_version').fetchone()[0]
            if version:
                self.check()
                if version == SCHEMA_VERSION:
                    return
            else:
                self.db.execute('''CREATE TABLE scenarios (
                    scene TEXT PRIMARY KEY, source TEXT NOT NULL, initial TEXT NOT NULL,
                    config TEXT NOT NULL, config_digest TEXT NOT NULL, beat INTEGER NOT NULL,
                    version INTEGER NOT NULL, state TEXT NOT NULL, UNIQUE(scene,source))''')
                foreign = 'FOREIGN KEY(scene,source) REFERENCES scenarios(scene,source)'
                prefix = 'scene TEXT NOT NULL, source TEXT NOT NULL'
                for table in CURRENT:
                    self.db.execute(f'CREATE TABLE {table} ({prefix}, unit TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(scene,unit), {foreign})')
                for table in FRAMES:
                    self.db.execute(f'CREATE TABLE {table} ({prefix}, beat INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY(scene,beat), {foreign})')
                self.db.execute(f'''CREATE TABLE wind_observations ({prefix}, beat INTEGER NOT NULL,
                    revision INTEGER NOT NULL, event TEXT NOT NULL, data TEXT NOT NULL,
                    PRIMARY KEY(scene,beat,revision), {foreign})''')
                self.db.execute(f'''CREATE TABLE incidents ({prefix}, generation INTEGER NOT NULL, data TEXT NOT NULL,
                    PRIMARY KEY(scene,generation), {foreign})''')
                self.db.execute(f'''CREATE TABLE receipts (seq INTEGER PRIMARY KEY, {prefix}, event TEXT NOT NULL,
                    payload TEXT NOT NULL, result TEXT NOT NULL, UNIQUE(scene,event), {foreign})''')
                for table in (*FRAMES,'receipts','wind_observations'):
                    for op in ('UPDATE','DELETE'):
                        self.db.execute(f'''CREATE TRIGGER {table}_no_{op.lower()} BEFORE {op} ON {table}
                            BEGIN SELECT RAISE(ABORT,'immutable fact'); END''')
                self.db.execute('''CREATE TRIGGER frozen_scene BEFORE UPDATE OF source,initial,config,config_digest
                    ON scenarios BEGIN SELECT RAISE(ABORT,'immutable initial state'); END''')
            self._migrate_inertia(version)
            self.db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')

    def _migrate_inertia(self, from_version):
        prefix = 'scene TEXT NOT NULL, source TEXT NOT NULL'
        foreign = 'FOREIGN KEY(scene,source) REFERENCES scenarios(scene,source)'
        self.db.execute(f'''CREATE TABLE IF NOT EXISTS supports ({prefix}, support_event TEXT NOT NULL,
            data TEXT NOT NULL, PRIMARY KEY(scene,support_event), {foreign})''')
        self.db.execute(f'''CREATE TABLE IF NOT EXISTS support_states ({prefix}, support_event TEXT NOT NULL,
            track TEXT NOT NULL, beat INTEGER NOT NULL, data TEXT NOT NULL,
            PRIMARY KEY(scene,support_event,track,beat), {foreign})''')
        existing = {r[0] for r in self.db.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='support_states'")}
        for op in ('UPDATE', 'DELETE'):
            name = f'support_states_no_{op.lower()}'
            if name not in existing:
                self.db.execute(f'''CREATE TRIGGER {name} BEFORE {op} ON support_states
                    BEGIN SELECT RAISE(ABORT,'immutable fact'); END''')

    def scene(self, scene):
        return self.db.execute('SELECT * FROM scenarios WHERE scene=?',(scene,)).fetchone()

    def put(self, table, scene, source, key, value):
        command = 'INSERT OR REPLACE' if table in (*CURRENT,'incidents') else 'INSERT'
        self.db.execute(f'{command} INTO {table} VALUES (?,?,?,?)',(scene,source,key,encode(value)))

    def get(self, table, scene, column, value):
        row = self.db.execute(f'SELECT data FROM {table} WHERE scene=? AND {column}=?',(scene,value)).fetchone()
        return None if row is None else json.loads(row[0])

    def observation(self, scene, beat):
        row = self.db.execute('''SELECT * FROM wind_observations WHERE scene=? AND beat=?
            ORDER BY revision DESC LIMIT 1''',(scene,beat)).fetchone()
        if row is None:
            return dict(beat=beat, missing=True)
        return dict(json.loads(row['data']), beat=beat, revision=row['revision'], event_id=row['event'], source=row['source'])

    def observe(self, scene, source, beat, event, data):
        revision = self.observation(scene,beat).get('revision',0)+1
        self.db.execute('INSERT INTO wind_observations VALUES (?,?,?,?,?,?)',
                        (scene,source,beat,revision,event,encode(data)))
        return self.observation(scene,beat)
