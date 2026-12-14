"""Synthetic trial access state machine, concurrency, recovery and quota tests.

Execute on ZeroClave only. Uses temporary directories and synthetic STEP bytes;
no CAD engine, SMS, AI model, network or real customer data.
"""
from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'tests')]

from cad_documents import CadDocumentStore
from cad_manufacturing import CadManufacturingService
from customer_upload_quota import LIMIT as QUOTA_LIMIT
from customer_upload_service import CustomerBatchQuoteService, CustomerUploadService
from prep_record import atomic_write, digest
from test_batch_quote_service import STEP, zipped
from test_customer_upload_http import customer_geometry
from trial_access import TrialAccessStore
from trial_leads import TrialLeadStore
from workbench_store import WorkbenchError

PROFILE = {
    'event_id': 'profile-init',
    'expected_revision': 0,
    'company': '合成审批工厂A',
    'contact_name': '张工',
    'contact_method': 'phone',
    'contact_value': '13800001111',
    'manufacturing_type': 'sheet_metal',
    'contact_consent': False,
}


def step_variant(tag):
    marker = ('/* synthetic-' + str(tag) + ' */').encode('ascii')
    return STEP.replace(b'DATA;', b'DATA;\n' + marker, 1)


class TrialAccessServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='trial-access-unit-')
        base = Path(self.temp.name)
        self.leads = TrialLeadStore(base / 'trial-leads')
        self.access = self.leads.access
        self.assertIsInstance(self.access, TrialAccessStore)
        cad = CadDocumentStore(base / 'cad')
        manufacturing = CadManufacturingService(cad)
        self.calls = []
        self.fail_cad = False

        def processor(row, content):
            self.calls.append(row['id'])
            if self.fail_cad:
                raise ValueError('synthetic CAD failure')
            return customer_geometry(row, content)

        self.batches = CustomerBatchQuoteService(base / 'batches', cad, manufacturing,
                                                 processor=processor, poll_seconds=0.02)
        self.portal = CustomerUploadService(base / 'portal', self.batches, trial_access=self.access)

    def tearDown(self):
        self.batches.close()
        self.temp.cleanup()

    def new_owner(self, *, save_profile=True, consent=False, company='合成审批工厂A', phone='13800001111'):
        _, owner = self.portal.new_session()
        if save_profile:
            self.leads.save_profile(owner, {
                **PROFILE,
                'company': company,
                'contact_value': phone,
                'contact_consent': consent,
            })
        return owner

    def lead_id_for(self, owner):
        with self.leads._db() as db:
            return self.leads._lead(db, owner=owner)['id']

    def apply_and_approve(self, owner, *, apply_event='apply-1', approve_event='approve-1', case_name='case.step'):
        current = self.access.status(owner)
        applied = self.access.apply(owner, {
            'event_id': apply_event,
            'expected_revision': current['revision'],
            'case_name': case_name,
            'note': '申请合成试用',
        })
        lead_id = self.lead_id_for(owner)
        decided = self.access.staff_decide(lead_id, 'approve', {
            'event_id': approve_event,
            'access_id': applied['request']['id'],
            'expected_revision': applied['request']['revision'],
            'note': '核准单案例体验',
        }, actor='reviewer_one')
        return applied['request'], decided['request']

    def wait_batch(self, owner, batch_id):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            order = self.portal.get(owner, batch_id)
            if order['status'] not in {'queued', 'running'}:
                return order
            time.sleep(0.03)
        self.fail('Synthetic batch worker did not finish in time.')

    def test_marketing_opt_out_stays_unverified_and_old_interest_never_auto_approves(self):
        owner = self.new_owner(consent=False)
        # Old sales/consultation application in applications table never grants access.
        self.leads.record_interest(owner, {
            'event_id': 'legacy-interest',
            'interest': 'factory_trial',
            'note': '旧版意向单',
            'contact_consent': False,
        })
        initial = self.access.status(owner)
        self.assertEqual(initial['status'], 'none')
        self.assertFalse(initial['can_upload'])
        self.assertEqual(initial['verification_status'], 'unverified')
        with self.assertRaises(WorkbenchError) as denied:
            self.portal.precheck_upload(owner, 'upload-denied')
        self.assertEqual((denied.exception.status, denied.exception.code), (403, 'trial_approval_required'))

        _, approved = self.apply_and_approve(owner)
        self.assertEqual(approved['status'], 'approved')
        self.assertEqual(approved['verification_status'], 'unverified')
        profile = self.leads.profile(owner)
        self.assertFalse(profile['contact_consent'])
        self.assertEqual(profile['verification_status'], 'unverified')
        detail = self.leads.staff_get(self.lead_id_for(owner))
        self.assertFalse(detail['can_contact'])
        self.assertEqual(detail['status'], 'do_not_contact')
        self.assertTrue(detail['trial_access']['can_upload'])
        self.assertEqual(detail['trial_access']['status'], 'approved')

    def test_privileged_fields_and_duplicate_staff_clicks_cannot_mint_extra_permits(self):
        owner = self.new_owner()
        for injected in (
            {'approved': True},
            {'status': 'approved'},
            {'verified': True},
            {'verification_status': 'verified'},
            {'owner': 'f' * 64},
        ):
            with self.subTest(injected=injected), self.assertRaises(WorkbenchError) as bad:
                self.access.apply(owner, {'event_id': 'bad-apply', 'expected_revision': 0, **injected})
            self.assertEqual(bad.exception.status, 400)

        first_apply = self.access.apply(owner, {'event_id': 'apply-idem', 'expected_revision': 0, 'note': '一次申请'})
        replay_apply = self.access.apply(owner, {'event_id': 'apply-idem', 'expected_revision': 0, 'note': '一次申请'})
        self.assertTrue(replay_apply['replayed'])
        self.assertEqual(first_apply['request']['id'], replay_apply['request']['id'])
        with self.assertRaises(WorkbenchError) as conflict:
            self.access.apply(owner, {'event_id': 'apply-idem', 'expected_revision': 0, 'note': '篡改内容'})
        self.assertEqual(conflict.exception.code, 'event_conflict')
        with self.assertRaises(WorkbenchError) as active:
            self.access.apply(owner, {'event_id': 'apply-second', 'expected_revision': first_apply['access']['revision']})
        self.assertEqual(active.exception.code, 'trial_access_active')

        lead_id = self.lead_id_for(owner)
        approve_payload = {
            'event_id': 'staff-click-1',
            'access_id': first_apply['request']['id'],
            'expected_revision': first_apply['request']['revision'],
            'note': '通过',
        }
        approved_once = self.access.staff_decide(lead_id, 'approve', approve_payload, actor='admin_a')
        approved_replay = self.access.staff_decide(lead_id, 'approve', approve_payload, actor='admin_a')
        self.assertFalse(approved_once['replayed'])
        self.assertTrue(approved_replay['replayed'])
        with self.assertRaises(WorkbenchError) as stale:
            self.access.staff_decide(lead_id, 'approve', {**approve_payload, 'event_id': 'staff-click-2'}, actor='admin_a')
        self.assertEqual(stale.exception.code, 'revision_conflict')
        with self.assertRaises(WorkbenchError) as invalid_transition:
            self.access.staff_decide(lead_id, 'approve', {
                **approve_payload,
                'event_id': 'staff-click-3',
                'expected_revision': approved_once['request']['revision'],
            }, actor='admin_a')
        self.assertEqual(invalid_transition.exception.code, 'invalid_access_transition')

    def test_concurrent_two_uploads_on_single_approval_admit_at_most_one(self):
        owner = self.new_owner()
        self.apply_and_approve(owner)
        barrier = threading.Barrier(2)

        def attempt(index):
            barrier.wait(timeout=5)
            try:
                order = self.portal.upload(
                    owner, f'case-{index}.step', step_variant(index), f'concurrent-upload-{index}'
                )
                return ('ok', order['id'])
            except WorkbenchError as exc:
                return ('err', exc.code, exc.status)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(attempt, (1, 2)))
        successes = [row for row in outcomes if row[0] == 'ok']
        failures = [row for row in outcomes if row[0] == 'err']
        self.assertEqual(len(successes), 1, outcomes)
        self.assertEqual(len(failures), 1, outcomes)
        self.assertEqual(failures[0][1:], ('trial_approval_required', 403))
        self.assertEqual(self.portal.quota(owner)['used'], 1)
        status = self.access.status(owner)
        self.assertEqual(status['status'], 'bound')
        self.assertFalse(status['can_upload'])
        self.assertTrue(status['can_apply'])

    def test_cookie_clear_profile_change_event_replay_and_reapply_for_second_case(self):
        owner_a = self.new_owner(company='同号工厂', phone='13800009999')
        self.apply_and_approve(owner_a)

        # Clearing cookie -> new session with identical company and phone cannot inherit approval.
        owner_cleared = self.new_owner(company='同号工厂', phone='13800009999')
        self.assertEqual(self.access.status(owner_cleared)['status'], 'none')
        with self.assertRaises(WorkbenchError) as cleared_err:
            self.portal.upload(owner_cleared, 'case.step', STEP, 'cleared-upload')
        self.assertEqual(cleared_err.exception.code, 'trial_approval_required')

        # Another session mutating its profile to match owner_a cannot inherit approval.
        owner_other = self.new_owner(company='另一家工厂', phone='13900008888')
        rev = self.leads.profile(owner_other)['revision']
        self.leads.save_profile(owner_other, {
            **PROFILE,
            'event_id': 'mutate-to-a',
            'expected_revision': rev,
            'company': '同号工厂',
            'contact_value': '13800009999',
        })
        self.assertEqual(self.access.status(owner_other)['status'], 'none')
        with self.assertRaises(WorkbenchError) as other_err:
            self.portal.upload(owner_other, 'case.step', STEP, 'other-upload')
        self.assertEqual(other_err.exception.code, 'trial_approval_required')

        # Owner A binds case 1; replaying same event + file is idempotent; changing file or event is rejected.
        content_one = step_variant('one')
        first_order = self.portal.upload(owner_a, 'first.step', content_one, 'upload-case-1')
        replayed_order = self.portal.upload(owner_a, 'first.step', content_one, 'upload-case-1')
        self.assertEqual(first_order['id'], replayed_order['id'])
        self.assertEqual(self.portal.quota(owner_a)['used'], 1)
        with self.assertRaises(WorkbenchError) as changed_file:
            self.portal.upload(owner_a, 'first.step', step_variant('mutated'), 'upload-case-1')
        self.assertEqual(changed_file.exception.code, 'event_conflict')
        with self.assertRaises(WorkbenchError) as second_case_unapproved:
            self.portal.upload(owner_a, 'second.step', step_variant('two'), 'upload-case-2')
        self.assertEqual(second_case_unapproved.exception.code, 'trial_approval_required')

        # Explicitly re-applying and getting staff approval unlocks case 2.
        self.apply_and_approve(owner_a, apply_event='apply-2', approve_event='approve-2', case_name='second.step')
        second_order = self.portal.upload(owner_a, 'second.step', step_variant('two'), 'upload-case-2')
        self.assertNotEqual(first_order['id'], second_order['id'])
        self.assertEqual(self.portal.quota(owner_a)['used'], 2)

    def test_validation_failure_keeps_permit_while_unknown_storage_failure_holds_reservation_and_recovers(self):
        owner = self.new_owner()
        self.apply_and_approve(owner)

        # Format failures before batch creation do not burn permit or quota.
        for bad_name, bad_bytes, expected_status in (
            ('archive.zip', zipped([('a.step', STEP)]), 415),
            ('broken.step', b'not-a-step-file', 400),
        ):
            with self.assertRaises(WorkbenchError) as fmt_err:
                self.portal.upload(owner, bad_name, bad_bytes, 'bad-fmt')
            self.assertEqual(fmt_err.exception.status, expected_status)
        self.assertTrue(self.access.status(owner)['can_upload'])
        self.assertEqual(self.portal.quota(owner)['used'], 0)

        # Synchronous 400 validation failure inside batches.create (with no folder created) also releases reservation.
        with patch.object(self.batches, 'create', side_effect=WorkbenchError('STEP校验失败', 'invalid_step', 400)):
            with self.assertRaises(WorkbenchError) as sync_err:
                self.portal.upload(owner, 'sync-bad.step', STEP, 'sync-bad-event')
            self.assertEqual(sync_err.exception.status, 400)
        self.assertEqual(self.access.status(owner)['status'], 'approved')
        self.assertEqual(self.portal.quota(owner)['used'], 0)

        # Ambiguous/unknown storage failure AFTER TrialAccessStore.reserve_upload MUST NOT refund permit.
        part_bytes = step_variant('recover-me')
        with patch('customer_upload_quota.CustomerUploadQuota.save',
                   side_effect=WorkbenchError('存储暂不可用', 'customer_upload_quota_unavailable', 503)):
            with self.assertRaises(WorkbenchError) as storage_err:
                self.portal.upload(owner, 'recover.step', part_bytes, 'recover-event')
            self.assertEqual(storage_err.exception.status, 503)

        after_fail = self.access.status(owner)
        self.assertEqual(after_fail['status'], 'reserved')
        self.assertFalse(after_fail['can_upload'])
        # Switching to a different event/file cannot reuse the reserved permit.
        with self.assertRaises(WorkbenchError) as switch_err:
            self.portal.upload(owner, 'other.step', step_variant('other'), 'different-event')
        self.assertEqual(switch_err.exception.code, 'trial_approval_required')
        with self.assertRaises(WorkbenchError) as tamper_err:
            self.portal.upload(owner, 'recover.step', step_variant('tampered'), 'recover-event')
        self.assertEqual(tamper_err.exception.code, 'event_conflict')

        # Retrying the exact same (owner, event_id, name, content) recovers and completes binding.
        recovered = self.portal.upload(owner, 'recover.step', part_bytes, 'recover-event')
        self.assertEqual(recovered['name'], 'recover.step')
        self.assertEqual(self.access.status(owner)['status'], 'bound')
        self.assertEqual(self.portal.quota(owner)['used'], 1)

    def test_start_retry_process_pricing_gates_legacy_uploaded_bind_and_accepted_replays(self):
        # Simulate historical orders created before trial_flow_enabled was turned on.
        legacy_portal = CustomerUploadService(self.portal.root, self.batches, trial_access=None)
        owner = self.new_owner()
        self.batches.start_worker()

        legacy_uploaded = legacy_portal.upload(owner, 'legacy-uploaded.step', step_variant('lu'), 'legacy-u1')
        self.fail_cad = True
        legacy_failed_init = legacy_portal.upload(owner, 'legacy-failed.step', step_variant('lf'), 'legacy-f1')
        legacy_portal.start(owner, legacy_failed_init['id'], {
            'event_id': 'legacy-f-start',
            'expected_revision': legacy_failed_init['revision'],
            'order_sets': 5,
        })
        legacy_failed = self.wait_batch(owner, legacy_failed_init['id'])
        self.assertEqual(legacy_failed['status'], 'completed_with_issues')
        self.assertEqual(legacy_failed['files'][0]['status'], 'failed')
        self.assertTrue(legacy_failed['can_retry'])
        self.fail_cad = False

        quota_before = self.portal.quota(owner)['used']
        self.assertEqual(quota_before, 2)

        # Under trial_access gate: unapproved start on legacy uploaded & unapproved retry on legacy failed are rejected.
        with self.assertRaises(WorkbenchError) as unapproved_start:
            self.portal.start(owner, legacy_uploaded['id'], {
                'event_id': 'try-start-unapproved',
                'expected_revision': legacy_uploaded['revision'],
                'order_sets': 3,
            })
        self.assertEqual(unapproved_start.exception.code, 'trial_approval_required')
        with self.assertRaises(WorkbenchError) as unapproved_retry:
            self.portal.retry(owner, legacy_failed['id'], {
                'event_id': 'try-retry-unapproved',
                'expected_revision': legacy_failed['revision'],
            })
        self.assertEqual(unapproved_retry.exception.code, 'trial_approval_required')

        # Replaying the ALREADY-ACCEPTED start event on legacy_failed returns saved snapshot without scheduling work.
        calls_before = len(self.calls)
        replayed = self.portal.start(owner, legacy_failed['id'], {
            'event_id': 'legacy-f-start',
            'expected_revision': legacy_failed_init['revision'],
            'order_sets': 5,
        })
        self.assertEqual(replayed['id'], legacy_failed['id'])
        self.assertEqual(len(self.calls), calls_before)
        with self.assertRaises(WorkbenchError) as f_start_conflict:
            self.portal.start(owner, legacy_failed['id'], {
                'event_id': 'legacy-f-start',
                'expected_revision': legacy_failed_init['revision'] + 1,
                'order_sets': 5,
            })
        self.assertEqual((f_start_conflict.exception.code, f_start_conflict.exception.status),
                         ('event_conflict', 409))
        self.assertEqual(len(self.calls), calls_before)

        # If a retry was already accepted before trial_flow_enabled, replaying that retry event also returns saved receipt.
        legacy_retry_init = legacy_portal.upload(owner, 'legacy-retry.step', step_variant('lr'), 'legacy-r1')
        self.fail_cad = True
        legacy_portal.start(owner, legacy_retry_init['id'], {
            'event_id': 'legacy-r-start',
            'expected_revision': legacy_retry_init['revision'],
            'order_sets': 2,
        })
        legacy_retry_failed = self.wait_batch(owner, legacy_retry_init['id'])
        self.fail_cad = False
        legacy_portal.retry(owner, legacy_retry_failed['id'], {
            'event_id': 'legacy-r-retry',
            'expected_revision': legacy_retry_failed['revision'],
        })
        legacy_retry_done = self.wait_batch(owner, legacy_retry_failed['id'])
        self.assertEqual(legacy_retry_done['status'], 'completed')
        quota_before = self.portal.quota(owner)['used']
        self.assertEqual(quota_before, 3)
        calls_before_retry_replay = len(self.calls)
        replayed_retry = self.portal.retry(owner, legacy_retry_done['id'], {
            'event_id': 'legacy-r-retry',
            'expected_revision': legacy_retry_failed['revision'],
        })
        self.assertEqual(replayed_retry['status'], 'completed')
        self.assertEqual(len(self.calls), calls_before_retry_replay)

        # Approving 1 permit allows legacy_uploaded first start to bind WITHOUT charging upload quota again,
        # while legacy_failed retry STILL cannot steal or bypass without its own bound permit.
        self.apply_and_approve(owner, apply_event='apply-legacy', approve_event='approve-legacy')
        with self.assertRaises(WorkbenchError) as still_blocked_retry:
            self.portal.retry(owner, legacy_failed['id'], {
                'event_id': 'try-retry-steal',
                'expected_revision': legacy_failed['revision'],
            })
        self.assertEqual(still_blocked_retry.exception.code, 'trial_approval_required')

        started = self.portal.start(owner, legacy_uploaded['id'], {
            'event_id': 'legacy-u-start',
            'expected_revision': legacy_uploaded['revision'],
            'order_sets': 4,
        })
        self.assertIn(started['status'], {'queued', 'running', 'completed'})
        finished = self.wait_batch(owner, legacy_uploaded['id'])
        self.assertEqual(finished['status'], 'completed')
        self.assertEqual(self.portal.quota(owner)['used'], quota_before, 'Legacy uploaded bind must not re-charge quota.')
        self.assertEqual(self.access.status(owner)['status'], 'bound')

        # Revoking the bound permit blocks NEW process-pricing POSTs, while GETs and accepted start replay still work.
        lead_id = self.lead_id_for(owner)
        bound_req = self.access.status(owner)['active_request']
        self.access.staff_decide(lead_id, 'revoke', {
            'event_id': 'revoke-bound',
            'access_id': bound_req['id'],
            'expected_revision': bound_req['revision'],
            'note': '撤销后续重算',
        }, actor='admin_a')
        run_id = finished['quote']['run_id']
        plan = self.portal.process_pricing(owner, finished['id'], run_id, None)
        self.assertIn('plan_digest', plan)
        with self.assertRaises(WorkbenchError) as revoked_pricing:
            self.portal.process_pricing(owner, finished['id'], run_id, {
                'event_id': 'new-pricing-after-revoke',
                'expected_revision': plan['expected_revision'],
                'plan_digest': plan['plan_digest'],
            })
        self.assertEqual(revoked_pricing.exception.code, 'trial_access_revoked')
        calls_after = len(self.calls)
        replay_after_revoke = self.portal.start(owner, finished['id'], {
            'event_id': 'legacy-u-start',
            'expected_revision': legacy_uploaded['revision'],
            'order_sets': 4,
        })
        self.assertEqual(replay_after_revoke['status'], 'completed')
        self.assertEqual(len(self.calls), calls_after)
        with self.assertRaises(WorkbenchError) as u_start_conflict:
            self.portal.start(owner, finished['id'], {
                'event_id': 'legacy-u-start',
                'expected_revision': legacy_uploaded['revision'] + 1,
                'order_sets': 4,
            })
        self.assertEqual((u_start_conflict.exception.code, u_start_conflict.exception.status),
                         ('event_conflict', 409))
        self.assertEqual(len(self.calls), calls_after)

    def test_already_queued_order_continues_worker_and_global_ten_upload_limit_stays_enforced(self):
        # An already-queued historical order resumes and finishes when worker starts.
        legacy_portal = CustomerUploadService(self.portal.root, self.batches, trial_access=None)
        queued_owner = self.new_owner(company='排队恢复厂', phone='13812340000')
        queued_order = legacy_portal.upload(queued_owner, 'queued.step', step_variant('q0'), 'queued-0')
        legacy_portal.start(queued_owner, queued_order['id'], {
            'event_id': 'queued-start-0',
            'expected_revision': queued_order['revision'],
            'order_sets': 2,
        })
        self.assertEqual(self.portal.get(queued_owner, queued_order['id'])['status'], 'queued')
        self.batches.start_worker()
        resumed = self.wait_batch(queued_owner, queued_order['id'])
        self.assertEqual(resumed['status'], 'completed')

        # Consume remaining 9 global upload slots with approved permits (total = 10 = QUOTA_LIMIT).
        for idx in range(1, QUOTA_LIMIT):
            owner = self.new_owner(company=f'配额厂{idx}', phone=f'1381234{idx:04d}')
            self.apply_and_approve(owner, apply_event=f'ap-{idx}', approve_event=f'ok-{idx}')
            self.portal.upload(owner, f'part-{idx}.step', step_variant(f'q{idx}'), f'quota-ev-{idx}')

        self.assertEqual(self.portal.quota(queued_owner)['limit'], 10)
        self.assertEqual(self.portal.quota(queued_owner)['used'], 10)
        self.assertTrue(self.portal.quota(queued_owner)['blocked'])

        # Approving an 11th trial permit NEVER resets or bypasses the durable 10-upload quota ledger.
        eleventh = self.new_owner(company='第十一厂', phone='13899990000')
        self.apply_and_approve(eleventh, apply_event='ap-11', approve_event='ok-11')
        with self.assertRaises(WorkbenchError) as exhausted:
            self.portal.upload(eleventh, 'part-11.step', step_variant('q11'), 'quota-ev-11')
        self.assertEqual((exhausted.exception.status, exhausted.exception.code),
                         (429, 'customer_upload_quota_exhausted'))
        self.assertEqual(self.access.status(eleventh)['status'], 'approved')

    def test_unapproved_revoked_and_conflict_paths_raise_expected_workbench_errors(self):
        owner = self.new_owner()
        self.assertFalse(self.access.can_attempt_upload(owner))
        with self.assertRaises(WorkbenchError) as unapproved:
            self.access.precheck_upload(owner)
        self.assertEqual((unapproved.exception.code, unapproved.exception.status),
                         ('trial_approval_required', 403))

        _, approved = self.apply_and_approve(owner, apply_event='err-ap-1', approve_event='err-ok-1')
        lead_id = self.lead_id_for(owner)
        self.access.staff_decide(lead_id, 'revoke', {
            'event_id': 'err-rev-1',
            'access_id': approved['id'],
            'expected_revision': approved['revision'],
            'note': '撤销未用资格',
        }, actor='admin_a')
        self.assertFalse(self.access.can_attempt_upload(owner))
        with self.assertRaises(WorkbenchError) as revoked:
            self.access.precheck_upload(owner)
        self.assertEqual((revoked.exception.code, revoked.exception.status),
                         ('trial_access_revoked', 403))

        # Batch collision in reserve_upload raises 409 event_conflict WorkbenchError.
        owner_two = self.new_owner(company='冲突测试厂', phone='13877776666')
        self.apply_and_approve(owner_two, apply_event='err-ap-2', approve_event='err-ok-2')
        ev_one = CustomerUploadService._event(owner_two, 'collide-a')
        ev_two = CustomerUploadService._event(owner_two, 'collide-b')
        sha = hashlib.sha256(STEP).hexdigest()
        sig = digest(['a.step', sha])
        batch_id = 'BATCH-' + hashlib.sha256(ev_one.encode()).hexdigest()[:32]
        claim = self.access.reserve_upload(owner_two, ev_one, batch_id, 'a.step', sha, sig)
        self.access.accept_upload(owner_two, claim['id'], ev_one, batch_id, sig)
        self.apply_and_approve(owner_two, apply_event='err-ap-3', approve_event='err-ok-3')
        with self.assertRaises(WorkbenchError) as conflict:
            self.access.reserve_upload(owner_two, ev_two, batch_id, 'a.step', sha, sig)
        self.assertEqual((conflict.exception.code, conflict.exception.status), ('event_conflict', 409))

    def test_historical_metered_upload_replay_preserves_approval_and_fails_closed_on_tamper(self):
        legacy_portal = CustomerUploadService(self.portal.root, self.batches, trial_access=None)
        owner = self.new_owner(company='历史重放厂', phone='13866665555')
        other = self.new_owner(company='异主厂', phone='13866664444')
        part_bytes = step_variant('hist-metered')
        original = legacy_portal.upload(owner, 'metered.step', part_bytes, 'metered-ev-1')
        self.assertEqual(self.portal.quota(owner)['used'], 1)

        # Replay without any approval succeeds and returns the exact projection without new work or quota use.
        self.assertEqual(self.access.status(owner)['status'], 'none')
        self.portal.precheck_upload(owner, 'metered-ev-1')
        replay_unapproved = self.portal.upload(owner, 'metered.step', part_bytes, 'metered-ev-1')
        self.assertEqual(replay_unapproved, original)
        self.assertEqual(self.portal.quota(owner)['used'], 1)
        self.assertEqual(self.calls, [])

        # Replay when holding a fresh approved permit does NOT consume that permit.
        self.apply_and_approve(owner, apply_event='keep-ap', approve_event='keep-ok')
        replay_with_approval = self.portal.upload(owner, 'metered.step', part_bytes, 'metered-ev-1')
        self.assertEqual(replay_with_approval['id'], original['id'])
        after_status = self.access.status(owner)
        self.assertEqual(after_status['status'], 'approved')
        self.assertTrue(after_status['can_upload'])
        self.assertEqual(self.portal.quota(owner)['used'], 1)

        # Changed file content with same event_id still rejects with 409 event_conflict; foreign owner rejects.
        with self.assertRaises(WorkbenchError) as diff_file:
            self.portal.upload(owner, 'metered.step', step_variant('mutated-metered'), 'metered-ev-1')
        self.assertEqual((diff_file.exception.code, diff_file.exception.status), ('event_conflict', 409))
        with self.assertRaises(WorkbenchError) as foreign_unapproved:
            self.portal.upload(other, 'metered.step', part_bytes, 'metered-ev-1')
        self.assertEqual((foreign_unapproved.exception.code, foreign_unapproved.exception.status),
                         ('trial_approval_required', 403))

        # Metadata mismatch between batch _customer_upload_quota and quota ledger fails closed (503).
        with self.batches._lock(original['id']):
            tampered = self.batches._read(original['id'])
            tampered['_customer_upload_quota'] = {**tampered['_customer_upload_quota'], 'epoch': '0' * 64}
            self.batches._save(tampered)
        with self.assertRaises(WorkbenchError) as closed_err:
            self.portal.upload(owner, 'metered.step', part_bytes, 'metered-ev-1')
        self.assertEqual((closed_err.exception.code, closed_err.exception.status),
                         ('customer_upload_quota_unavailable', 503))
        self.assertEqual(self.access.status(owner)['status'], 'approved')

    def test_legacy_multi_step_zip_cannot_start_or_consume_permit_while_single_step_binds(self):
        self.batches.start_worker()
        owner = self.new_owner(company='历史压缩包厂', phone='13855554444')
        zip_bytes = zipped([('a.step', step_variant('za')), ('b.step', step_variant('zb'))])
        zip_event = CustomerUploadService._event(owner, 'legacy-zip-ev')
        created_zip = self.batches.create('historical-bundle.zip', zip_bytes, zip_event)
        with self.batches._lock(created_zip['id']):
            zip_state = self.batches._read(created_zip['id'])
            zip_state['_customer_owner'] = owner
            zip_state['_customer_policy'] = 'customer-process-demo-v1'
            self.batches._save(zip_state)

        legacy_portal = CustomerUploadService(self.portal.root, self.batches, trial_access=None)
        single_legacy = legacy_portal.upload(owner, 'legacy-single.step', step_variant('ls1'), 'legacy-s1')
        quota_before = self.portal.quota(owner)['used']
        self.assertEqual(quota_before, 1)

        # Historical ZIP remains readable via GET/list.
        fetched_zip = self.portal.get(owner, created_zip['id'])
        self.assertEqual(len(fetched_zip['files']), 2)
        self.assertIn(created_zip['id'], [row['id'] for row in self.portal.list(owner)['orders']])

        # Even with an approved permit, starting the multi-STEP ZIP is rejected before consuming permit or queueing.
        self.apply_and_approve(owner, apply_event='zip-ap', approve_event='zip-ok')
        with self.assertRaises(WorkbenchError) as zip_denied:
            self.portal.start(owner, created_zip['id'], {
                'event_id': 'try-zip-start',
                'expected_revision': fetched_zip['revision'],
                'order_sets': 2,
            })
        self.assertEqual((zip_denied.exception.code, zip_denied.exception.status), ('customer_step_only', 415))
        self.assertEqual(self.access.status(owner)['status'], 'approved')
        self.assertTrue(self.access.status(owner)['can_upload'])
        self.assertEqual(self.portal.quota(owner)['used'], quota_before)
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.batches._read(created_zip['id']).get('_customer_start_request'))

        # Oversized single STEP also cannot consume the permit on legacy start.
        with patch('customer_upload_service.MAX_CUSTOMER_STEP_BYTES', 16):
            with self.assertRaises(WorkbenchError) as too_large:
                self.portal.start(owner, single_legacy['id'], {
                    'event_id': 'try-large-start',
                    'expected_revision': single_legacy['revision'],
                    'order_sets': 2,
                })
            self.assertEqual((too_large.exception.code, too_large.exception.status), ('too_large', 413))
        self.assertEqual(self.access.status(owner)['status'], 'approved')

        # The preserved permit still binds and starts the valid legacy single-STEP order without re-charging quota.
        self.portal.start(owner, single_legacy['id'], {
            'event_id': 'ok-single-start',
            'expected_revision': single_legacy['revision'],
            'order_sets': 3,
        })
        done_single = self.wait_batch(owner, single_legacy['id'])
        self.assertEqual(done_single['status'], 'completed')
        self.assertEqual(self.access.status(owner)['status'], 'bound')
        self.assertEqual(self.portal.quota(owner)['used'], quota_before)


if __name__ == '__main__':
    unittest.main()
