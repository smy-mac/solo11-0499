"""Transactional command journal and replayable entity revisions."""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def instant(value):
    dt = datetime.fromisoformat(value)
    if dt.utcoffset() is None or 'T' not in value:
        raise ValueError('timezone-aware ISO timestamp required')
    return dt.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def integer(value, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError('invalid integer')
    return value


class Reject(Exception):
    def __init__(self, reason, evidence=(), **details):
        self.result = decision(reason, evidence, **details)


def decision(reason='OK', evidence=(), **details):
    return dict(ok=reason == 'OK', reason=reason, evidence=sorted(set(evidence)), **details)


def connect(path):
    db = sqlite3.connect(path, timeout=0.25, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    return db


def initialize(db, fixture):
    clock = instant(fixture['clock'])
    db.executescript('BEGIN IMMEDIATE;\n' + Path(__file__).with_name('schema.sql').read_text())
    try:
        db.execute('INSERT INTO metadata VALUES (?,?)', ('clock', encode(clock)))
        db.execute('INSERT INTO commands VALUES (1,?,?,?,?,?)', ('@fixture', 'init', clock, '{}', encode(decision(seq=1))))
        store = Store(db, 1, clock)
        for kind, objects in fixture['objects'].items():
            for key, body in objects.items():
                store.put(kind, key, body)
        db.commit()
    except BaseException:
        db.rollback()
        raise


class Store:
    def __init__(self, db, seq=None, now=None):
        self.db, self.seq, self.now = db, seq, now
        self.ordinal = 0

    def get(self, kind, key):
        row = self.db.execute('SELECT body FROM projection WHERE kind=? AND id=?', (kind, key)).fetchone()
        if row is None:
            raise Reject('UNKNOWN_OBJECT', [key], kind=kind)
        return json.loads(row[0])

    def all(self, kind):
        rows = self.db.execute('SELECT body FROM projection WHERE kind=? ORDER BY id', (kind,))
        return [json.loads(row[0]) for row in rows]

    def put(self, kind, key, body):
        body = dict(body, id=key, revision=self.seq)
        payload = encode(body)
        self.ordinal += 1
        self.db.execute('INSERT INTO facts VALUES (?,?,?,?,?)', (self.seq, self.ordinal, kind, key, payload))
        self.db.execute('''INSERT INTO projection VALUES (?,?,?,?) ON CONFLICT(kind,id)
                           DO UPDATE SET seq=excluded.seq, body=excluded.body''', (kind, key, self.seq, payload))
        return body

    def new(self, kind, key, body):
        if self.db.execute('SELECT 1 FROM projection WHERE kind=? AND id=?', (kind, key)).fetchone():
            raise Reject('ALREADY_EXISTS', [key])
        return self.put(kind, key, body)

    def expect(self, kind, key, revision):
        body = self.get(kind, key)
        if body['revision'] != integer(revision, 1):
            raise Reject('STALE_VERSION', [key, *body.get('evidence',[])], revision=body['revision'])
        return body


def execute(db, route, data, handler):
    data = dict(data, at=instant(data['at']))
    for field in ('from', 'until'):
        if field in data:
            data[field] = instant(data[field])
    for field in ('id', 'actor'):
        if not isinstance(data[field], str) or not data[field] or data[field].startswith('@'):
            raise ValueError(f'invalid {field}')
    payload = encode(data)
    db.execute('BEGIN IMMEDIATE')
    try:
        old = db.execute('SELECT * FROM commands WHERE id=?', (data['id'],)).fetchone()
        if old:
            db.commit()
            if (old['route'], old['request']) == (route, payload):
                return json.loads(old['result'])
            return decision('ID_CONFLICT', [data['id']], seq=old['seq'], accepted=old['accepted'])
        # The fixture anchors a logical clock. Observed forward timestamps advance it.
        previous = db.execute('SELECT accepted FROM commands ORDER BY seq DESC LIMIT 1').fetchone()[0]
        now = max(data['at'], previous)
        seq = db.execute('INSERT INTO commands(id,route,accepted,request,result) VALUES (?,?,?,?,?)',
                         (data['id'], route, now, payload, 'null')).lastrowid
        store = Store(db, seq, now)
        if now != previous and route != 'crew weather':
            from .capacity import reconcile, weather_signature
            if weather_signature(store, previous) != weather_signature(store, now):
                reconcile(store, data['id'], weather_changed=True)
        db.execute('SAVEPOINT domain')
        try:
            result = handler(store, data)
        except Reject as exc:
            db.execute('ROLLBACK TO domain')
            result = exc.result
        db.execute('RELEASE domain')
        result.update(seq=seq, accepted=now, command=data['id'])
        db.execute('UPDATE commands SET result=? WHERE seq=?', (encode(result), seq))
        db.commit()
        return result
    except BaseException:
        db.rollback()
        raise


def replay(db, cutoff=None, sequence=None):
    time = instant(cutoff) if cutoff else '9999'
    seq = db.execute('SELECT coalesce(max(seq),0) FROM commands WHERE accepted<=? AND seq<=?',
                     (time, sequence if sequence is not None else 2**63-1)).fetchone()[0]
    entities = {}
    for row in db.execute('SELECT * FROM facts WHERE seq<=? ORDER BY seq,ordinal', (seq,)):
        entities.setdefault(row['kind'], {})[row['id']] = json.loads(row['body'])
    return seq, entities
