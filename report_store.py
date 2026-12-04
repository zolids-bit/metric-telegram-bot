"""Private SQLite snapshots and conservative delivery state for daily reports."""

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3

from main import exact_json


class DeliveryStateError(RuntimeError):
    pass


def scope_key(snapshot):
    return f"1:{snapshot['pool'].lower()}:{snapshot['wallet'].lower()}"


class ReportStore:
    def __init__(self, path):
        path = Path(path)
        if path.is_symlink():
            raise DeliveryStateError('Report database cannot be a symbolic link')
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path, timeout=20)
        self.connection.row_factory = sqlite3.Row
        version, = self.connection.execute('PRAGMA user_version').fetchone()
        if version not in (0, 1):
            self.connection.close()
            raise DeliveryStateError('Unsupported report database version')
        self.connection.executescript('''
            CREATE TABLE IF NOT EXISTS reports (
                report_id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                report_date TEXT NOT NULL,
                run_type TEXT NOT NULL,
                block_number INTEGER NOT NULL,
                block_hash TEXT NOT NULL,
                snapshot_json TEXT NOT NULL,
                accounting_json TEXT NOT NULL,
                message TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('prepared','sending','sent','failed','unknown')),
                prepared_utc TEXT NOT NULL,
                updated_utc TEXT NOT NULL,
                message_id INTEGER,
                UNIQUE(scope,report_date,run_type)
            );
            CREATE INDEX IF NOT EXISTS reports_history ON reports(scope,block_number);
            PRAGMA user_version=1;
        ''')

    def close(self):
        self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def delivery_status(self, scope, day, run_type='daily'):
        row = self.connection.execute(
            'SELECT status FROM reports WHERE scope=? AND report_date=? AND run_type=?',
            (scope, day, run_type)).fetchone()
        return None if row is None else row['status']

    def previous(self, scope, block):
        row = self.connection.execute('''
            SELECT snapshot_json,accounting_json FROM reports
            WHERE scope=? AND status='sent' AND run_type='daily' AND block_number<?
            ORDER BY block_number DESC LIMIT 1
        ''', (scope, block)).fetchone()
        if row is None:
            return None
        return {'snapshot': json.loads(row['snapshot_json']),
                'accounting': json.loads(row['accounting_json'])}

    def checkpoint(self, scope):
        """Reuse verified financial evidence, even if Telegram later failed."""
        row = self.connection.execute('''
            SELECT snapshot_json,accounting_json FROM reports
            WHERE scope=? ORDER BY block_number DESC LIMIT 1
        ''', (scope,)).fetchone()
        if row is None:
            return None
        return {'snapshot': json.loads(row['snapshot_json']),
                'accounting': json.loads(row['accounting_json'])}

    def prepare(self, snapshot, accounting, message, day, run_type='daily'):
        scope = scope_key(snapshot)
        identity = hashlib.sha256(f'{scope}:{day}:{run_type}'.encode()).hexdigest()
        now = datetime.now(timezone.utc).isoformat()
        snapshot_json = json.dumps(exact_json(snapshot))
        accounting_json = json.dumps(exact_json(accounting))
        with self.connection:
            self.connection.execute('BEGIN IMMEDIATE')
            status = self.delivery_status(scope, day, run_type)
            if status == 'sent':
                raise DeliveryStateError('Report already delivered for this date')
            if status in ('sending', 'unknown'):
                raise DeliveryStateError('Previous delivery outcome is uncertain; manual review required before any resend')
            if status == 'prepared':
                existing = self.connection.execute('''
                    SELECT snapshot_json,accounting_json,message FROM reports WHERE report_id=?
                ''', (identity,)).fetchone()
                if tuple(existing) == (snapshot_json, accounting_json, message):
                    return identity
                raise DeliveryStateError('Prepared report content is immutable; manual review required before replacing it')
            values = (identity, scope, day, run_type, int(snapshot['block']),
                      snapshot['block_hash'], snapshot_json,
                      accounting_json, message, 'prepared', now, now)
            self.connection.execute('''
                INSERT INTO reports(report_id,scope,report_date,run_type,block_number,
                    block_hash,snapshot_json,accounting_json,message,status,prepared_utc,updated_utc)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(report_id) DO UPDATE SET block_number=excluded.block_number,
                    block_hash=excluded.block_hash,snapshot_json=excluded.snapshot_json,
                    accounting_json=excluded.accounting_json,message=excluded.message,
                    status='prepared',updated_utc=excluded.updated_utc,message_id=NULL
            ''', values)
        return identity

    def begin_delivery(self, identity):
        self._transition(identity, 'prepared', 'sending')

    def finish_delivery(self, identity, message_id):
        if type(message_id) is not int:
            raise DeliveryStateError('Telegram message acknowledgement is invalid')
        self._transition(identity, 'sending', 'sent', message_id)

    def fail_delivery(self, identity, uncertain):
        self._transition(identity, 'sending', 'unknown' if uncertain else 'failed')

    def _transition(self, identity, before, after, message_id=None):
        with self.connection:
            result = self.connection.execute('''
                UPDATE reports SET status=?,message_id=?,updated_utc=?
                WHERE report_id=? AND status=?
            ''', (after, message_id, datetime.now(timezone.utc).isoformat(), identity, before))
            if result.rowcount != 1:
                raise DeliveryStateError('Delivery state changed unexpectedly; no automatic resend')
