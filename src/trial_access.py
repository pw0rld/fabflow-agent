"""Case-scoped trial access requests and staff approvals over TrialLeadStore.

Approvals are independent of marketing consent, sales follow-up status, and
phone verification (which remains unverified). Every approved permit binds to
at most one (owner, batch_id, upload_signature) tuple.
"""
from __future__ import annotations

import re
import uuid

from prep_record import stamp
from trial_leads import (BATCH, CUSTOMER_EVENT, LEAD, _event, _owner, _payload,
                         _require, _revision, _signature, _text)
from workbench_store import WorkbenchError

ACCESS_ID = re.compile(r'ACC-[a-f0-9]{32}\Z')
HEX64 = re.compile(r'[a-f0-9]{64}\Z')
ACCESS_STATUSES = {'pending', 'approved', 'reserved', 'bound', 'rejected', 'revoked'}
FILTER_STATUSES = ACCESS_STATUSES | {'none'}
ACTIVE_REQUEST_STATUSES = {'pending', 'approved', 'reserved'}
STAFF_ACTIONS = {'approve', 'reject', 'revoke'}
MAX_ACCESS_REQUESTS = 30
VERSION = 'trial-case-access-v1'


def ensure_schema(db):
    columns = {row['name'] for row in db.execute('PRAGMA table_info(leads)').fetchall()}
    if 'access_revision' not in columns:
        db.execute('ALTER TABLE leads ADD COLUMN access_revision INTEGER NOT NULL DEFAULT 0')
    db.executescript('''
        CREATE TABLE IF NOT EXISTS access_requests (
            id TEXT PRIMARY KEY,
            lead_id TEXT NOT NULL REFERENCES leads(id),
            owner TEXT NOT NULL,
            status TEXT NOT NULL,
            revision INTEGER NOT NULL,
            case_name TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            decision_by TEXT NOT NULL DEFAULT '',
            decision_note TEXT NOT NULL DEFAULT '',
            decided_at TEXT,
            claim_status TEXT,
            claim_event TEXT,
            bound_batch_id TEXT,
            bound_name TEXT NOT NULL DEFAULT '',
            source_sha256 TEXT,
            upload_signature TEXT,
            reserved_at TEXT,
            bound_at TEXT,
            revoked_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(owner, claim_event),
            UNIQUE(bound_batch_id)
        );
        CREATE INDEX IF NOT EXISTS access_requests_lead
            ON access_requests(lead_id, created_at DESC, id DESC);
        CREATE INDEX IF NOT EXISTS access_requests_owner_status
            ON access_requests(owner, status);
    ''')


def _access_id(value):
    _require(isinstance(value, str) and ACCESS_ID.fullmatch(value), '试用资格编号无效。')
    return value


def _hex64(value, label):
    _require(isinstance(value, str) and HEX64.fullmatch(value), label + '无效。')
    return value


def _claim_event(value):
    _require(isinstance(value, str) and CUSTOMER_EVENT.fullmatch(value), '上传事件编号无效。')
    return value


class TrialAccessStore:
    """Durable case-permit state machine sharing TrialLeadStore's SQLite file."""

    def __init__(self, leads):
        self.leads = leads
        if not getattr(leads, '_access_schema_ready', False):
            with self.leads._db(write=True) as db:
                ensure_schema(db)
            leads._access_schema_ready = True

    @staticmethod
    def _requests(db, lead_id):
        return db.execute(
            'SELECT * FROM access_requests WHERE lead_id=? ORDER BY created_at DESC, rowid DESC',
            (lead_id,),
        ).fetchall()

    @staticmethod
    def _customer_request(row):
        if row is None:
            return None
        return {
            'id': row['id'],
            'status': row['status'],
            'revision': row['revision'],
            'case_name': row['case_name'],
            'note': row['note'],
            'bound_batch_id': row['bound_batch_id'],
            'bound_name': row['bound_name'] or None,
            'claim_status': row['claim_status'],
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
            'decided_at': row['decided_at'],
            'bound_at': row['bound_at'],
            'revoked_at': row['revoked_at'],
            'verification_status': 'unverified',
        }

    @staticmethod
    def _staff_request(row, *, detail=False):
        if row is None:
            return None
        result = {
            'id': row['id'],
            'status': row['status'],
            'revision': row['revision'],
            'case_name': row['case_name'],
            'note': row['note'],
            'claim_status': row['claim_status'],
            'bound_batch_id': row['bound_batch_id'],
            'bound_name': row['bound_name'] or None,
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
            'decided_at': row['decided_at'],
            'bound_at': row['bound_at'],
            'revoked_at': row['revoked_at'],
            'verification_status': 'unverified',
        }
        if detail:
            result.update(
                decision_by=row['decision_by'] or None,
                decision_note=row['decision_note'],
                upload_signature=row['upload_signature'],
                source_sha256=row['source_sha256'],
            )
        return result

    @classmethod
    def _summary_from_rows(cls, lead, rows, *, staff=False):
        if lead is None:
            return {
                'revision': 0,
                'status': 'none',
                'profile_ready': False,
                'can_apply': False,
                'can_upload': False,
                'request_count': 0,
                'bound_count': 0,
                'active_request': None,
                'verification_status': 'unverified',
            }
        latest = rows[0] if rows else None
        active = next((row for row in rows if row['status'] in ACTIVE_REQUEST_STATUSES), None)
        approved = next((row for row in rows if row['status'] == 'approved' and row['bound_batch_id'] is None), None)
        effective = active or latest
        projector = cls._staff_request if staff else cls._customer_request
        result = {
            'revision': lead['access_revision'],
            'status': effective['status'] if effective is not None else 'none',
            'can_apply': active is None and len(rows) < MAX_ACCESS_REQUESTS,
            'can_upload': approved is not None,
            'request_count': len(rows),
            'bound_count': sum(row['status'] == 'bound' for row in rows),
            'verification_status': 'unverified',
        }
        if staff:
            result['latest_request'] = projector(latest, detail=False)
            result['active_request'] = projector(active, detail=False)
        else:
            result['profile_ready'] = True
            result['active_request'] = projector(effective)
        return result

    def staff_summary(self, db, lead):
        rows = self._requests(db, lead['id'])
        return self._summary_from_rows(lead, rows, staff=True)

    def staff_requests(self, db, lead):
        return [self._staff_request(row, detail=True) for row in self._requests(db, lead['id'])]

    def status(self, owner, *, enabled=True):
        owner = _owner(owner)
        with self.leads._db() as db:
            lead = self.leads._lead(db, owner=owner)
            rows = self._requests(db, lead['id']) if lead is not None else []
            summary = self._summary_from_rows(lead, rows, staff=False)
            return {
                'enabled': bool(enabled),
                'verification_available': False,
                **summary,
                'requests': [self._customer_request(row) for row in rows],
            }

    def apply(self, owner, payload, *, enabled=True):
        owner = _owner(owner)
        required = {'event_id', 'expected_revision'}
        _payload(payload, required | {'case_name', 'note'}, required)
        event = _event(payload['event_id'])
        expected = _revision(payload['expected_revision'])
        case_name = _text(payload.get('case_name', ''), 240, '案例名称', empty=True)
        note = _text(payload.get('note', ''), 2000, '试用说明', empty=True, multiline=True)
        signature = _signature({'expected_revision': expected, 'case_name': case_name, 'note': note})
        with self.leads._db(write=True) as db:
            previous = self.leads._replay(db, owner, event, 'access_apply', signature)
            lead = self.leads._lead(db, owner=owner)
            _require(lead is not None, '请先保存公司与联系资料。', 'trial_profile_required', 409)
            if previous is not None:
                row = db.execute(
                    'SELECT * FROM access_requests WHERE id=? AND lead_id=? AND owner=?',
                    (previous['result_id'], lead['id'], owner),
                ).fetchone()
                _require(row is not None, '试用申请记录不可用。', 'trial_store_unavailable', 503)
                rows = self._requests(db, lead['id'])
                return {
                    'access': {'enabled': bool(enabled), 'verification_available': False,
                               **self._summary_from_rows(lead, rows)},
                    'request': self._customer_request(row),
                    'replayed': True,
                }
            _require(expected == lead['access_revision'],
                     '试用资格状态已更新，请刷新后重试。', 'revision_conflict', 409)
            rows = self._requests(db, lead['id'])
            _require(not any(row['status'] in ACTIVE_REQUEST_STATUSES for row in rows),
                     '当前已有待审核或尚未使用的试用资格，请先完成当前案例。', 'trial_access_active', 409)
            _require(len(rows) < MAX_ACCESS_REQUESTS,
                     '试用资格申请次数已达上限，请联系工作人员。', 'trial_access_limit', 429)
            now = stamp()
            access_id = 'ACC-' + uuid.uuid4().hex
            next_revision = lead['access_revision'] + 1
            db.execute(
                '''INSERT INTO access_requests(
                    id, lead_id, owner, status, revision, case_name, note,
                    created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?)''',
                (access_id, lead['id'], owner, 'pending', next_revision, case_name, note, now, now),
            )
            db.execute('UPDATE leads SET access_revision=?, updated_at=? WHERE id=?',
                       (next_revision, now, lead['id']))
            self.leads._audit(db, lead['id'], 'customer', 'trial_access_requested',
                              {'access_id': access_id, 'case_name': case_name,
                               'profile_revision': lead['revision']}, now)
            self.leads._save_event(db, owner, event, 'access_apply', signature, access_id, now)
            updated_lead = self.leads._lead(db, lead_id=lead['id'])
            updated_rows = self._requests(db, lead['id'])
            created = next(row for row in updated_rows if row['id'] == access_id)
            return {
                'access': {'enabled': bool(enabled), 'verification_available': False,
                           **self._summary_from_rows(updated_lead, updated_rows)},
                'request': self._customer_request(created),
                'replayed': False,
            }

    def staff_decide(self, lead_id, action, payload, *, actor='authenticated_staff'):
        _require(isinstance(lead_id, str) and LEAD.fullmatch(lead_id), '线索不存在。', 'not_found', 404)
        _require(action in STAFF_ACTIONS, '审批动作无效。')
        actor = _text(actor, 80, '操作员')
        required = {'event_id', 'access_id', 'expected_revision'}
        _payload(payload, required | {'note'}, required)
        event = _event(payload['event_id'])
        access_id = _access_id(payload['access_id'])
        expected = _revision(payload['expected_revision'])
        note = _text(payload.get('note', ''), 2000, '审批备注', empty=True, multiline=True)
        signature = _signature({'actor': actor, 'action': action, 'access_id': access_id,
                                'expected_revision': expected, 'note': note})
        operation = 'access_' + action
        with self.leads._db(write=True) as db:
            lead = self.leads._lead(db, lead_id=lead_id)
            previous = self.leads._replay(db, 'staff_access:' + lead_id, event, operation, signature)
            if previous is not None:
                row = db.execute('SELECT * FROM access_requests WHERE id=? AND lead_id=?',
                                 (previous['result_id'], lead_id)).fetchone()
                _require(row is not None, '试用资格记录不可用。', 'trial_store_unavailable', 503)
                return {
                    'lead': self.leads._staff_projection(db, lead, detail=True),
                    'request': self._staff_request(row, detail=True),
                    'replayed': True,
                }
            row = db.execute('SELECT * FROM access_requests WHERE id=? AND lead_id=?',
                             (access_id, lead_id)).fetchone()
            _require(row is not None, '试用资格申请不存在。', 'not_found', 404)
            _require(expected == row['revision'],
                     '试用资格状态已更新，请刷新后重试。', 'revision_conflict', 409)
            if action in {'approve', 'reject'}:
                _require(row['status'] == 'pending',
                         '当前申请状态不允许执行该审批操作。', 'invalid_access_transition', 409)
                target_status = 'approved' if action == 'approve' else 'rejected'
            else:
                _require(row['status'] in {'approved', 'reserved', 'bound'},
                         '当前资格状态不可撤销。', 'invalid_access_transition', 409)
                target_status = 'revoked'
            now = stamp()
            next_revision = lead['access_revision'] + 1
            if action in {'approve', 'reject'}:
                db.execute(
                    '''UPDATE access_requests
                       SET status=?, revision=?, decision_by=?, decision_note=?, decided_at=?, updated_at=?
                       WHERE id=?''',
                    (target_status, next_revision, actor, note, now, now, access_id),
                )
            else:
                db.execute(
                    '''UPDATE access_requests
                       SET status='revoked', revision=?, decision_by=?, decision_note=?, revoked_at=?, updated_at=?
                       WHERE id=?''',
                    (next_revision, actor, note, now, now, access_id),
                )
            db.execute('UPDATE leads SET access_revision=?, updated_at=? WHERE id=?',
                       (next_revision, now, lead_id))
            self.leads._audit(
                db, lead_id, actor, 'trial_access_' + target_status,
                {'access_id': access_id, 'from_status': row['status'], 'status': target_status,
                 'bound_batch_id': row['bound_batch_id'], 'note': note},
                now,
            )
            self.leads._save_event(db, 'staff_access:' + lead_id, event, operation, signature, access_id, now)
            updated_lead = self.leads._lead(db, lead_id=lead_id)
            updated_row = db.execute('SELECT * FROM access_requests WHERE id=?', (access_id,)).fetchone()
            return {
                'lead': self.leads._staff_projection(db, updated_lead, detail=True),
                'request': self._staff_request(updated_row, detail=True),
                'replayed': False,
            }

    def can_attempt_upload(self, owner, claim_event=None):
        """Fast read-only check before reading an HTTP upload body."""
        try:
            self.precheck_upload(owner, claim_event=claim_event)
            return True
        except WorkbenchError:
            return False

    def has_claim_event(self, owner, claim_event):
        """Return whether this owner has any trial permit record tied to claim_event."""
        owner = _owner(owner)
        claim_event = _claim_event(claim_event)
        with self.leads._db() as db:
            row = db.execute(
                'SELECT 1 FROM access_requests WHERE owner=? AND claim_event=? LIMIT 1',
                (owner, claim_event),
            ).fetchone()
            return row is not None

    def precheck_upload(self, owner, claim_event=None):
        """Raise 401/403 before reading upload bytes when no usable permit exists."""
        owner = _owner(owner)
        with self.leads._db() as db:
            lead = self.leads._lead(db, owner=owner)
            _require(lead is not None, '请先在官网体验页保存企业资料，再提交体验。', 'trial_profile_required', 403)
            approved = db.execute(
                "SELECT 1 FROM access_requests WHERE lead_id=? AND owner=? AND status='approved' AND bound_batch_id IS NULL LIMIT 1",
                (lead['id'], owner),
            ).fetchone()
            if approved is not None:
                return
            if claim_event is not None and CUSTOMER_EVENT.fullmatch(claim_event):
                existing = db.execute(
                    'SELECT status, claim_status FROM access_requests WHERE lead_id=? AND owner=? AND claim_event=?',
                    (lead['id'], owner, claim_event),
                ).fetchone()
                if existing is not None:
                    if existing['status'] in {'reserved', 'bound'}:
                        return
                    if existing['status'] == 'revoked' and existing['claim_status'] == 'accepted':
                        return
                    if existing['status'] == 'revoked':
                        raise _revoked_error()
            revoked = db.execute(
                "SELECT 1 FROM access_requests WHERE lead_id=? AND owner=? AND status='revoked' LIMIT 1",
                (lead['id'], owner),
            ).fetchone()
            if revoked is not None and not db.execute(
                "SELECT 1 FROM access_requests WHERE lead_id=? AND owner=? AND status IN ('pending','bound','reserved') LIMIT 1",
                (lead['id'], owner),
            ).fetchone():
                raise _revoked_error()
            raise _approval_required_error()

    def reserve_upload(self, owner, claim_event, batch_id, name, source_sha256, upload_signature,
                       *, already_accepted_order=False):
        """Atomically reserve or recover a single-case upload permit."""
        owner = _owner(owner)
        claim_event = _claim_event(claim_event)
        _require(isinstance(batch_id, str) and BATCH.fullmatch(batch_id), '关联资料编号无效。')
        clean_name = _text(name, 240, '文件名')
        source_sha256 = _hex64(source_sha256, '文件摘要')
        upload_signature = _hex64(upload_signature, '上传签名')
        with self.leads._db(write=True) as db:
            lead = self.leads._lead(db, owner=owner)
            _require(lead is not None, '请先在官网体验页保存企业资料，再提交体验。', 'trial_profile_required', 403)
            existing = db.execute(
                'SELECT * FROM access_requests WHERE owner=? AND claim_event=?',
                (owner, claim_event),
            ).fetchone()
            if existing is not None:
                _require(existing['lead_id'] == lead['id']
                         and existing['bound_batch_id'] == batch_id
                         and existing['source_sha256'] == source_sha256
                         and existing['upload_signature'] == upload_signature,
                         '同一上传请求对应的文件已变化。', 'event_conflict', 409)
                if existing['status'] == 'revoked':
                    if existing['claim_status'] == 'accepted' and already_accepted_order:
                        return self._claim_receipt(existing, replayed=True)
                    raise _revoked_error()
                _require(existing['status'] in {'reserved', 'bound'},
                         '试用资格记录状态异常。', 'trial_store_unavailable', 503)
                return self._claim_receipt(existing, replayed=True)
            other_batch = db.execute(
                'SELECT * FROM access_requests WHERE bound_batch_id=?', (batch_id,)
            ).fetchone()
            if other_batch is not None:
                raise _conflict_error()
            approved = db.execute(
                '''SELECT * FROM access_requests
                   WHERE lead_id=? AND owner=? AND status='approved'
                     AND bound_batch_id IS NULL AND claim_event IS NULL
                   ORDER BY created_at ASC, rowid ASC LIMIT 1''',
                (lead['id'], owner),
            ).fetchone()
            if approved is None:
                revoked = db.execute(
                    "SELECT 1 FROM access_requests WHERE lead_id=? AND owner=? AND status='revoked' LIMIT 1",
                    (lead['id'], owner),
                ).fetchone()
                if revoked is not None and not db.execute(
                    "SELECT 1 FROM access_requests WHERE lead_id=? AND owner=? AND status IN ('pending','bound','reserved') LIMIT 1",
                    (lead['id'], owner),
                ).fetchone():
                    raise _revoked_error()
                raise _approval_required_error()
            now = stamp()
            next_revision = lead['access_revision'] + 1
            db.execute(
                '''UPDATE access_requests
                   SET status='reserved', revision=?, claim_status='reserved', claim_event=?,
                       bound_batch_id=?, bound_name=?, source_sha256=?, upload_signature=?,
                       reserved_at=?, updated_at=?
                   WHERE id=?''',
                (next_revision, claim_event, batch_id, clean_name, source_sha256,
                 upload_signature, now, now, approved['id']),
            )
            db.execute('UPDATE leads SET access_revision=?, updated_at=? WHERE id=?',
                       (next_revision, now, lead['id']))
            self.leads._audit(
                db, lead['id'], 'system', 'trial_access_reserved',
                {'access_id': approved['id'], 'batch_id': batch_id, 'name': clean_name},
                now,
            )
            reserved = db.execute('SELECT * FROM access_requests WHERE id=?', (approved['id'],)).fetchone()
            return self._claim_receipt(reserved, replayed=False)

    def accept_upload(self, owner, access_id, claim_event, batch_id, upload_signature):
        """Finalize a reserved upload permit once quota and batch state are durable."""
        owner = _owner(owner)
        access_id = _access_id(access_id)
        claim_event = _claim_event(claim_event)
        _require(isinstance(batch_id, str) and BATCH.fullmatch(batch_id), '关联资料编号无效。')
        upload_signature = _hex64(upload_signature, '上传签名')
        with self.leads._db(write=True) as db:
            lead = self.leads._lead(db, owner=owner)
            _require(lead is not None, '体验资料记录不可用。', 'trial_store_unavailable', 503)
            row = db.execute(
                'SELECT * FROM access_requests WHERE id=? AND lead_id=? AND owner=?',
                (access_id, lead['id'], owner),
            ).fetchone()
            _require(row is not None and row['claim_event'] == claim_event
                     and row['bound_batch_id'] == batch_id
                     and row['upload_signature'] == upload_signature,
                     '试用资格绑定校验失败。', 'trial_store_unavailable', 503)
            if row['status'] == 'bound' and row['claim_status'] == 'accepted':
                return self._claim_receipt(row, replayed=True)
            if row['status'] == 'revoked':
                if row['claim_status'] == 'accepted':
                    return self._claim_receipt(row, replayed=True)
                raise _revoked_error()
            _require(row['status'] == 'reserved', '试用资格预留状态异常。', 'trial_store_unavailable', 503)
            now = stamp()
            next_revision = lead['access_revision'] + 1
            db.execute(
                '''UPDATE access_requests
                   SET status='bound', revision=?, claim_status='accepted', bound_at=?, updated_at=?
                   WHERE id=?''',
                (next_revision, now, now, access_id),
            )
            db.execute('UPDATE leads SET access_revision=?, updated_at=? WHERE id=?',
                       (next_revision, now, lead['id']))
            self.leads._audit(
                db, lead['id'], 'system', 'trial_access_bound',
                {'access_id': access_id, 'batch_id': batch_id, 'via': 'upload'},
                now,
            )
            bound = db.execute('SELECT * FROM access_requests WHERE id=?', (access_id,)).fetchone()
            return self._claim_receipt(bound, replayed=False)

    def release_validation_failure(self, owner, access_id, claim_event):
        """Release a reservation only on synchronous validation failure before order creation."""
        owner = _owner(owner)
        access_id = _access_id(access_id)
        claim_event = _claim_event(claim_event)
        with self.leads._db(write=True) as db:
            lead = self.leads._lead(db, owner=owner)
            if lead is None:
                return
            row = db.execute(
                'SELECT * FROM access_requests WHERE id=? AND lead_id=? AND owner=? AND claim_event=?',
                (access_id, lead['id'], owner, claim_event),
            ).fetchone()
            if row is None or row['status'] != 'reserved' or row['claim_status'] != 'reserved':
                return
            now = stamp()
            next_revision = lead['access_revision'] + 1
            db.execute(
                '''UPDATE access_requests
                   SET status='approved', revision=?, claim_status=NULL, claim_event=NULL,
                       bound_batch_id=NULL, bound_name='', source_sha256=NULL, upload_signature=NULL,
                       reserved_at=NULL, updated_at=?
                   WHERE id=?''',
                (next_revision, now, access_id),
            )
            db.execute('UPDATE leads SET access_revision=?, updated_at=? WHERE id=?',
                       (next_revision, now, lead['id']))
            self.leads._audit(
                db, lead['id'], 'system', 'trial_access_reservation_released',
                {'access_id': access_id, 'reason': 'validation_failure'},
                now,
            )

    def precheck_order(self, owner, batch_id, source_sha256, upload_signature, *, allow_approved=False):
        """Read-only check before mutating/enqueuing an existing order."""
        owner = _owner(owner)
        _require(isinstance(batch_id, str) and BATCH.fullmatch(batch_id), '关联资料编号无效。')
        source_sha256 = _hex64(source_sha256, '文件摘要')
        upload_signature = _hex64(upload_signature, '上传签名')
        with self.leads._db() as db:
            lead = self.leads._lead(db, owner=owner)
            _require(lead is not None, '请先在官网体验页保存企业资料，再提交体验。', 'trial_profile_required', 403)
            bound = db.execute(
                'SELECT * FROM access_requests WHERE bound_batch_id=?', (batch_id,)
            ).fetchone()
            if bound is not None:
                _require(bound['owner'] == owner and bound['lead_id'] == lead['id'],
                         '当前试用资格不属于该客户会话。', 'trial_approval_required', 403)
                if bound['status'] == 'revoked':
                    raise _revoked_error()
                _require(bound['status'] == 'bound' and bound['claim_status'] == 'accepted'
                         and bound['source_sha256'] == source_sha256
                         and bound['upload_signature'] == upload_signature,
                         '当前订单尚未完成试用资格绑定，请重试原上传请求或重新申请。',
                         'trial_approval_required', 403)
                return
            if allow_approved:
                approved = db.execute(
                    "SELECT 1 FROM access_requests WHERE lead_id=? AND owner=? AND status='approved' AND bound_batch_id IS NULL AND claim_event IS NULL LIMIT 1",
                    (lead['id'], owner),
                ).fetchone()
                if approved is not None:
                    return
            revoked = db.execute(
                "SELECT 1 FROM access_requests WHERE lead_id=? AND owner=? AND status='revoked' LIMIT 1",
                (lead['id'], owner),
            ).fetchone()
            if revoked is not None and not db.execute(
                "SELECT 1 FROM access_requests WHERE lead_id=? AND owner=? AND status IN ('pending','bound','reserved') LIMIT 1",
                (lead['id'], owner),
            ).fetchone():
                raise _revoked_error()
            raise _approval_required_error()

    def verify_or_bind_order(self, owner, batch_id, name, source_sha256, upload_signature,
                             *, allow_bind_approved=False, claim_event=None):
        """Verify case-bound permit for start/retry/process-pricing, or bind legacy uploaded batch."""
        owner = _owner(owner)
        _require(isinstance(batch_id, str) and BATCH.fullmatch(batch_id), '关联资料编号无效。')
        clean_name = _text(name, 240, '文件名')
        source_sha256 = _hex64(source_sha256, '文件摘要')
        upload_signature = _hex64(upload_signature, '上传签名')
        if claim_event is not None:
            claim_event = _claim_event(claim_event)
        with self.leads._db(write=True) as db:
            lead = self.leads._lead(db, owner=owner)
            _require(lead is not None, '请先在官网体验页保存企业资料，再提交体验。', 'trial_profile_required', 403)
            bound = db.execute(
                'SELECT * FROM access_requests WHERE bound_batch_id=?', (batch_id,)
            ).fetchone()
            if bound is not None:
                _require(bound['owner'] == owner and bound['lead_id'] == lead['id'],
                         '当前试用资格不属于该客户会话。', 'trial_approval_required', 403)
                if bound['status'] == 'revoked':
                    raise _revoked_error()
                _require(bound['status'] == 'bound' and bound['claim_status'] == 'accepted'
                         and bound['source_sha256'] == source_sha256
                         and bound['upload_signature'] == upload_signature,
                         '当前订单尚未完成试用资格绑定，请重试原上传请求或重新申请。',
                         'trial_approval_required', 403)
                return self._claim_receipt(bound, replayed=True)
            if not allow_bind_approved:
                raise _approval_required_error()
            approved = db.execute(
                '''SELECT * FROM access_requests
                   WHERE lead_id=? AND owner=? AND status='approved'
                     AND bound_batch_id IS NULL AND claim_event IS NULL
                   ORDER BY created_at ASC, rowid ASC LIMIT 1''',
                (lead['id'], owner),
            ).fetchone()
            if approved is None:
                revoked = db.execute(
                    "SELECT 1 FROM access_requests WHERE lead_id=? AND owner=? AND status='revoked' LIMIT 1",
                    (lead['id'], owner),
                ).fetchone()
                if revoked is not None and not db.execute(
                    "SELECT 1 FROM access_requests WHERE lead_id=? AND owner=? AND status IN ('pending','bound','reserved') LIMIT 1",
                    (lead['id'], owner),
                ).fetchone():
                    raise _revoked_error()
                raise _approval_required_error()
            now = stamp()
            next_revision = lead['access_revision'] + 1
            effective_event = claim_event or ('customer-' + ('0' * 32) + batch_id[-32:])
            db.execute(
                '''UPDATE access_requests
                   SET status='bound', revision=?, claim_status='accepted', claim_event=?,
                       bound_batch_id=?, bound_name=?, source_sha256=?, upload_signature=?,
                       reserved_at=?, bound_at=?, updated_at=?
                   WHERE id=?''',
                (next_revision, effective_event, batch_id, clean_name, source_sha256,
                 upload_signature, now, now, now, approved['id']),
            )
            db.execute('UPDATE leads SET access_revision=?, updated_at=? WHERE id=?',
                       (next_revision, now, lead['id']))
            self.leads._audit(
                db, lead['id'], 'system', 'trial_access_bound',
                {'access_id': approved['id'], 'batch_id': batch_id, 'via': 'legacy_uploaded_start'},
                now,
            )
            updated = db.execute('SELECT * FROM access_requests WHERE id=?', (approved['id'],)).fetchone()
            return self._claim_receipt(updated, replayed=False)

    @staticmethod
    def _claim_receipt(row, *, replayed):
        return {
            'version': VERSION,
            'id': row['id'],
            'owner': row['owner'],
            'batch_id': row['bound_batch_id'],
            'event': row['claim_event'],
            'source_sha256': row['source_sha256'],
            'signature': row['upload_signature'],
            'status': row['status'],
            'claim_status': row['claim_status'],
            'replayed': replayed,
        }


def _approval_required_error():
    return WorkbenchError('新案例需先提交试用申请并经工作人员批准后才能处理。', 'trial_approval_required', 403)


def _revoked_error():
    return WorkbenchError('当前试用资格已撤销，如需继续请重新提交试用申请。', 'trial_access_revoked', 403)


def _conflict_error():
    return WorkbenchError('该案例编号已关联其他试用请求。', 'event_conflict', 409)
