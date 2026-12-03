import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

from .exact import digest
from .joint import apply
from .store import Store, TABLES


def compare(original, rebuilt):
    for table in TABLES:
        fields = original.db.execute(f'PRAGMA table_info({table})').fetchall()
        keys = sorted((f for f in fields if f['pk']), key=lambda f: f['pk'])
        columns = ','.join(f['name'] for f in keys)
        sql = f'SELECT * FROM {table} ORDER BY {columns}'
        left = {tuple(r[k['name']] for k in keys): tuple(r) for r in original.db.execute(sql)}
        right = {tuple(r[k['name']] for k in keys): tuple(r) for r in rebuilt.db.execute(sql)}
        for key in sorted(left.keys() | right.keys()):
            if left.get(key) != right.get(key):
                return dict(code='AUDIT_ROW_MISMATCH', table=table, key=key)
    return None


def run(original):
    original.check()
    with original.transaction(write=False), TemporaryDirectory() as directory, Store(Path(directory)/'audit.sqlite') as rebuilt:
        rebuilt.init()
        for row in original.db.execute('SELECT * FROM receipts ORDER BY seq'):
            payload = json.loads(row['payload'])
            scene = original.scene(row['scene'])
            config = json.loads(scene['config'])
            if digest(config) != scene['config_digest']:
                return dict(code='AUDIT_CONFIG_MISMATCH', scene=row['scene'])
            result = apply(rebuilt,payload['scene'],payload['action'],payload['data'],payload['source'],config)
            if result != json.loads(row['result']):
                return dict(code='AUDIT_RECEIPT_MISMATCH', sequence=row['seq'],scene=row['scene'], event_id=row['event'])
        difference = compare(original,rebuilt)
        if difference:
            return difference
        if original.db.execute('PRAGMA foreign_key_check').fetchone():
            raise sqlite3.DatabaseError('foreign key check failed')
        return dict(code='OK', receipts=original.db.execute('SELECT count(*) FROM receipts').fetchone()[0])
