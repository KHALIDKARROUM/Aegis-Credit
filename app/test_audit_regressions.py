"""Regression coverage for the project audit's cross-workflow failures."""
from __future__ import annotations

import io
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier, Event
from unittest.mock import patch

import pandas as pd
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from app import services
from app.batch_processing import _process_row, process_batch
from app.forms import CaseOutcomeForm
from app.models import AssessmentCase, BatchAssessment, BatchRow, CaseOutcome, MonitoringRun, PolicyScenario, PolicyScenarioEvent
from app.test_workflows import add_to_group, make_audit, make_case
from app.workflows import create_policy_scenario


def csv_upload(*references):
    return (','.join(services.BATCH_INPUT_COLUMNS) + '\n' + '\n'.join(
        f'{ref},30,65000,5,RENT,8000,PERSONAL,6,N' for ref in references
    ) + '\n').encode()


@override_settings(LOCAL_DEMO_MODE=True, LOGIN_REQUIRED=False)
class BatchPrivacyRegressionTests(TestCase):
    def delete_subject(self, reference, **kwargs):
        call_command('delete_subject_data', applicant_reference=reference, requested_by='privacy-test',
                     stdout=io.StringIO(), **kwargs)

    def test_deletion_sanitizes_source_and_retry_preserves_redaction_and_other_rows(self):
        batch = BatchAssessment.objects.create(file_name='retry.csv', status='failed',
                                               upload_payload=csv_upload('DELETE-ME', 'KEEP-ME'))
        case = make_case(reference='DELETE-ME', batch=batch)
        BatchRow.objects.create(batch=batch, row_number=2, case=case, status='scored',
            applicant_reference='DELETE-ME', reference_digest=services.reference_digest('DELETE-ME'))
        self.delete_subject('delete-me')
        batch.refresh_from_db()
        self.assertIn(b'DELETE-ME', batch.upload_payload)
        self.delete_subject('delete-me', confirm=True)
        batch.refresh_from_db()
        self.assertNotIn(b'DELETE-ME', batch.upload_payload)
        process_batch(batch.id, retry_failed=True)
        self.assertFalse(AssessmentCase.objects.filter(applicant_reference_digest=services.reference_digest('DELETE-ME')).exists())
        self.assertTrue(AssessmentCase.objects.filter(applicant_reference_digest=services.reference_digest('KEEP-ME')).exists())
        self.assertEqual(batch.rows.get(row_number=2).status, 'redacted')

    def test_unprocessed_subject_is_redacted_and_stale_worker_cannot_write(self):
        token = uuid.uuid4()
        original = csv_upload('UNPROCESSED')
        batch = BatchAssessment.objects.create(file_name='pending.csv', status='processing',
                                               worker_token=token, upload_payload=original)
        raw_row = pd.read_csv(io.BytesIO(original)).iloc[0]
        self.delete_subject('UNPROCESSED', confirm=True)
        with self.assertRaisesRegex(RuntimeError, 'lease was lost'):
            _process_row(batch.id, 2, raw_row, {}, token)
        batch.refresh_from_db()
        self.assertEqual(batch.status, 'pending')
        self.assertIsNone(batch.worker_token)
        process_batch(batch.id)
        self.assertEqual(batch.rows.get().status, 'redacted')
        self.assertFalse(batch.cases.exists())

    def test_legacy_file_is_replaced_with_sanitized_payload(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            batch = BatchAssessment.objects.create(file_name='legacy.csv', status='failed')
            batch.input_file.save('legacy.csv', ContentFile(csv_upload('DELETE-LEGACY', 'KEEP-LEGACY')))
            storage, name = batch.input_file.storage, batch.input_file.name
            with self.captureOnCommitCallbacks(execute=True):
                self.delete_subject('DELETE-LEGACY', confirm=True)
            batch.refresh_from_db()
            self.assertFalse(storage.exists(name))
            self.assertFalse(batch.input_file)
            self.assertNotIn(b'DELETE-LEGACY', batch.upload_payload)
            self.assertIn(b'KEEP-LEGACY', batch.upload_payload)

    def test_unreadable_upload_blocks_deletion_atomically(self):
        case = make_case(reference='PRESERVE-UNTIL-INSPECTED')
        BatchAssessment.objects.create(file_name='unreadable.csv', upload_payload=b'broken,file\n1,2\n')
        with self.assertRaisesRegex(CommandError, 'Cannot inspect'):
            self.delete_subject(case.applicant_reference, confirm=True)
        self.assertTrue(AssessmentCase.objects.filter(pk=case.pk).exists())

    def test_mid_batch_cancellation_keeps_counts_and_downloadable_results(self):
        batch = BatchAssessment.objects.create(file_name='cancel.csv', upload_payload=csv_upload('FIRST', 'SECOND'))
        original = services.assessment_result
        def cancel(*args, **kwargs):
            result = original(*args, **kwargs)
            BatchAssessment.objects.filter(id=batch.id).update(cancel_requested=True)
            return result
        with patch('app.services.assessment_result', side_effect=cancel):
            process_batch(batch.id)
        batch.refresh_from_db()
        self.assertEqual(batch.status, 'cancelled')
        self.assertEqual(batch.valid_rows, 1)
        self.assertEqual(len(batch.results), 1)
        self.assertEqual(batch.upload_payload, b'')
        self.assertContains(self.client.get(reverse('batch-detail', args=[batch.id])), 'Download partial results')
        response = self.client.get(reverse('batch-results', args=[batch.id]))
        self.assertContains(response, 'FIRST')

    def test_failure_preserves_partial_counts_and_results(self):
        batch = BatchAssessment.objects.create(file_name='fail.csv', upload_payload=csv_upload('FIRST', 'SECOND'))
        original = services.assessment_result
        calls = 0
        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError('simulated interruption')
            return original(*args, **kwargs)
        with patch('app.services.assessment_result', side_effect=fail_second), self.assertRaises(RuntimeError):
            process_batch(batch.id)
        batch.refresh_from_db()
        self.assertEqual(batch.valid_rows, 1)
        self.assertEqual(len(batch.results), 1)
        self.assertEqual(batch.status, 'failed')


class InputAndOutcomeRegressionTests(TestCase):
    def test_csv_and_excel_references_preserve_leading_zeroes_and_na_literals(self):
        references = ['000123', 'NA', 'NULL', 'N/A', '']
        frame = pd.read_csv(io.BytesIO(csv_upload(*references)), dtype=str, keep_default_na=False)
        for suffix in ('csv', 'xlsx'):
            buffer = io.BytesIO()
            if suffix == 'csv':
                buffer.write(csv_upload(*references))
            else:
                frame.to_excel(buffer, index=False)
            buffer.seek(0)
            buffer.name = f'input.{suffix}'
            self.assertEqual(services.read_batch_upload(buffer)['applicant_reference'].tolist(), references)

    @override_settings(MAX_BATCH_ROWS=1)
    def test_excel_row_limit_is_enforced(self):
        frame = pd.read_csv(io.BytesIO(csv_upload('A', 'B')), dtype=str)
        buffer = io.BytesIO()
        frame.to_excel(buffer, index=False)
        buffer.seek(0)
        buffer.name = 'too-many.xlsx'
        with self.assertRaisesRegex(ValueError, 'current limit'):
            services.read_batch_upload(buffer)

    def test_web_and_model_reject_negative_and_future_outcomes(self):
        today = timezone.localdate()
        base = dict(outcome='performing', outcome_date=today, performance_window_end=today,
                    as_of_date=today, source='test')
        invalids = [dict(exposure_at_default=-100, loss_amount=-200),
                    dict(outcome_date=today + timedelta(days=1), as_of_date=today + timedelta(days=1)),
                    dict(outcome_date=today + timedelta(days=1)),
                    dict(performance_window_end=today + timedelta(days=1))]
        case = make_case()
        for changes in invalids:
            with self.subTest(changes=changes):
                self.assertFalse(CaseOutcomeForm({**base, **changes}).is_valid())
                with self.assertRaises(ValidationError):
                    CaseOutcome(case=case, **{**base, **changes}).save()

    def test_database_constraints_reject_negative_losses_even_on_bulk_write(self):
        today = timezone.localdate()
        outcome = CaseOutcome(case=make_case(), outcome='defaulted', outcome_date=today,
            performance_window_end=today, as_of_date=today, source='test', loss_amount=Decimal('-1'))
        with self.assertRaises(IntegrityError), transaction.atomic():
            CaseOutcome.objects.bulk_create([outcome])


@override_settings(LOCAL_DEMO_MODE=True, LOGIN_REQUIRED=False, SCORING_API_KEY='',
                   SCORING_API_KEYS={'client': 'a' * 32}, API_RATE_LIMIT_PER_MINUTE=100)
class ApiAndModelRegressionTests(TestCase):
    def post(self, payload=None, request_id=None):
        payload = payload if payload is not None else dict(person_age=30, person_income=65000,
            person_emp_length=5, person_home_ownership='RENT', loan_amnt=8000, loan_intent='PERSONAL',
            cb_person_cred_hist_length=6, cb_person_default_on_file='N')
        return self.client.post(reverse('score-api'), data=json.dumps(payload), content_type='application/json',
            HTTP_X_API_KEY='a' * 32, HTTP_IDEMPOTENCY_KEY=str(request_id or uuid.uuid4()))

    def test_replay_survives_model_outage_and_rejects_changed_requests(self):
        request_id = uuid.uuid4()
        first = self.post(request_id=request_id)
        self.assertEqual(first.status_code, 200)
        with patch('app.services.load_model_bundle', side_effect=services.ArtifactIntegrityError('offline')):
            replay = self.post(request_id=request_id)
            changed = dict(person_age=30, person_income=65001, person_emp_length=5,
                person_home_ownership='RENT', loan_amnt=8000, loan_intent='PERSONAL',
                cb_person_cred_hist_length=6, cb_person_default_on_file='N')
            conflict = self.post(changed, request_id)
            changed['person_income'] = 65000
            changed['loan_intent'] = 'NEW-CATEGORY'
            category_conflict = self.post(changed, request_id)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json(), first.json())
        self.assertEqual(replay['Idempotent-Replay'], 'true')
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(category_conflict.status_code, 409)
        self.assertEqual(AssessmentCase.objects.count(), 1)

    def test_invalid_utf8_is_a_client_error(self):
        response = self.client.post(reverse('score-api'), data=b'\xff', content_type='application/json', HTTP_X_API_KEY='a' * 32)
        self.assertEqual(response.status_code, 400)

    def test_real_success_and_error_responses_match_published_schema(self):
        from jsonschema import Draft202012Validator
        schema = services.openapi_schema()
        for name, response in [('ScoreResult', self.post()), ('Error', self.post({'unknown': 1})), ('Error', self.post({}))]:
            validator = Draft202012Validator({**schema, '$ref': f'#/components/schemas/{name}'})
            validator.validate(response.json())

    def test_saved_case_uses_manifest_digest_and_dashboard_uses_champion(self):
        self.post()
        manifest = services.load_model_manifest()
        self.assertEqual(AssessmentCase.objects.get().model_release_id, manifest['model_sha256'])
        dashboard = services.dashboard_data()
        self.assertEqual(dashboard['best_model'], dashboard['bundle']['model_name'])
        selected = dashboard['comparison'].set_index('model').loc[dashboard['best_model']]
        self.assertEqual(dashboard['best_f1'], selected['f1_score'])


@override_settings(LOCAL_DEMO_MODE=True, LOGIN_REQUIRED=True)
class InterfaceRegressionTests(TestCase):
    def login_as(self, group, username='role-user'):
        user = get_user_model().objects.create_user(username, password='test-password')
        add_to_group(user, group)
        self.client.force_login(user)
        return user

    def test_login_redirects_each_role_to_an_accessible_workflow(self):
        for group, destination in [('Analysts', 'assessment'), ('Legal Officers', 'case-list'), ('Reviewers', 'overview')]:
            with self.subTest(role=group):
                self.login_as(group, group.replace(' ', '-'))
                response = self.client.get(reverse('login-landing'), follow=True)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.redirect_chain[-1][0], reverse(destination))

    @override_settings(CURRENCY_CODE='MAD')
    def test_currency_instructions_follow_deployment_currency(self):
        self.login_as('Analysts')
        response = self.client.get(reverse('assessment'))
        self.assertContains(response, 'Annual income in MAD')
        self.assertNotContains(response, 'USD')

    def test_legal_monitoring_is_read_only_and_old_cohort_is_stale(self):
        self.login_as('Legal Officers')
        old = timezone.localdate() - timedelta(days=365)
        MonitoringRun.objects.create(as_of_date=old, window_start=old, window_end=old, model_version='2.2.0',
            sample_size=100, status='pass', metrics={'drift_rows':[{'feature':'income','status':'stable'}]},
            owner='test', input_digest='a' * 64)
        response = self.client.get(reverse('monitoring'))
        self.assertEqual(response.context['monitoring_status'], 'stale')
        self.assertNotContains(response, 'Record monitoring follow-up')

    def test_model_version_options_are_unique(self):
        self.login_as('Reviewers')
        make_audit(make_case(reference='ONE'))
        make_audit(make_case(reference='TWO'))
        response = self.client.get(reverse('monitoring'))
        self.assertEqual(list(response.context['model_versions']), ['2.2.0'])


class ScenarioRegressionTests(TestCase):
    def test_no_feasible_capacity_returns_no_recommendation(self):
        table = pd.DataFrame([dict(threshold=.2, false_positives=10, true_positives=20,
            false_negatives=5, true_negatives=65, recall=.8, precision=.66)])
        result = services.business_economics(table, average_exposure=10000, loss_given_default=.6,
            annual_margin=.08, review_cost=35, review_capacity=1)
        self.assertFalse(result['feasible'])
        self.assertEqual(result['recommended'], {})
        self.assertEqual(result['capacity_shortfall'], 29)

    def test_scenario_sequence_continues_existing_versions_and_event_is_atomic(self):
        PolicyScenario.objects.create(name='existing', version=4, assumptions={}, results={}, model_version='test')
        data = dict(name='existing', actor=None, assumptions={}, results={}, model_version='test')
        scenario = create_policy_scenario(**data)
        self.assertEqual(scenario.version, 5)
        with patch('app.workflows.PolicyScenarioEvent.objects.create', side_effect=RuntimeError('event failure')):
            with self.assertRaises(RuntimeError):
                create_policy_scenario(**data)
        self.assertEqual(create_policy_scenario(**data).version, 6)
        self.assertEqual(PolicyScenarioEvent.objects.count(), 2)


class HistoricalEncryptionMigrationTests(TransactionTestCase):
    def test_populated_upgrade_and_reverse_keep_json_and_plaintext_readable(self):
        leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        target = [('app', '0004_assessmentcase_legal_hold')]
        MigrationExecutor(connection).migrate(target)
        apps = MigrationExecutor(connection).loader.project_state(target).apps
        reference = 'LEGACY-' + 'X' * 73  # Fill the legacy varchar(80) column.
        case = apps.get_model('app', 'AssessmentCase').objects.create(applicant_reference=reference,
            application_data={'person_income':65000}, explanation_rows=[{'factor':'income'}], warnings=['verify'],
            reviewer_notes='legacy note', override_reason='', probability=.2, threshold=.3,
            risk_category='Low', screening_result='review', recommendation='review', model_version='old')
        batch = apps.get_model('app', 'BatchAssessment').objects.create(file_name='old.csv', results=[{'row':2}])
        MigrationExecutor(connection).migrate(leaves)
        upgraded = AssessmentCase.objects.get(id=case.id)
        self.assertEqual(upgraded.applicant_reference, reference)
        self.assertEqual(upgraded.applicant_reference_digest, services.reference_digest(reference))
        with connection.cursor() as cursor:
            cursor.execute('SELECT applicant_reference FROM app_assessmentcase')
            ciphertext = cursor.fetchone()[0]
        self.assertNotEqual(ciphertext, reference)
        self.assertGreater(len(ciphertext), 80)
        self.assertEqual(upgraded.application_data, {'person_income':65000})
        self.assertEqual(upgraded.reviewer_notes, 'legacy note')
        self.assertEqual(BatchAssessment.objects.get(id=batch.id).results, [{'row':2}])
        MigrationExecutor(connection).migrate(target)
        restored = apps.get_model('app', 'AssessmentCase').objects.get(id=case.id)
        self.assertEqual(restored.applicant_reference, reference)
        self.assertEqual(restored.application_data, {'person_income':65000})
        self.assertEqual(restored.reviewer_notes, 'legacy note')
        self.assertEqual(apps.get_model('app', 'BatchAssessment').objects.get(id=batch.id).results, [{'row':2}])


class ScenarioConcurrencyRegressionTests(TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_simultaneous_first_drafts_receive_distinct_versions(self):
        barrier = Barrier(2)
        def save():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return create_policy_scenario(name='concurrent', actor=None, assumptions={}, results={}, model_version='test').version
            finally:
                connection.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(lambda _: save(), range(2))), [1, 2])
        self.assertEqual(PolicyScenarioEvent.objects.count(), 2)

    @override_settings(LOCAL_DEMO_MODE=True, LOGIN_REQUIRED=False)
    @skipUnlessDBFeature('has_select_for_update')
    def test_deletion_waits_for_scoring_then_prevents_resurrection(self):
        services.load_model_bundle.cache_clear()
        services.load_model_bundle()
        batch = BatchAssessment.objects.create(file_name='concurrent.csv', upload_payload=csv_upload('DELETE-ME', 'KEEP-ME'))
        scoring_started, resume_scoring, deletion_started, deletion_done = Event(), Event(), Event(), Event()
        original = services.assessment_result
        def pause_prediction(*args, **kwargs):
            if not scoring_started.is_set():
                scoring_started.set()
                if not resume_scoring.wait(10):
                    raise RuntimeError('test did not release scoring')
            return original(*args, **kwargs)
        def worker():
            try:
                process_batch(batch.id)
            except RuntimeError as exc:
                if 'lease was lost' not in str(exc):
                    raise
            finally:
                connection.close()
        def delete():
            deletion_started.set()
            try:
                call_command('delete_subject_data', applicant_reference='DELETE-ME', requested_by='test',
                             confirm=True, stdout=io.StringIO())
                deletion_done.set()
            finally:
                connection.close()
        with patch('app.services.assessment_result', side_effect=pause_prediction), ThreadPoolExecutor(max_workers=2) as pool:
            scored = pool.submit(worker)
            self.assertTrue(scoring_started.wait(10))
            deleted = pool.submit(delete)
            self.assertTrue(deletion_started.wait(10))
            try:
                self.assertFalse(deletion_done.wait(.2))
            finally:
                resume_scoring.set()
            scored.result(timeout=20)
            deleted.result(timeout=20)
        batch.refresh_from_db()
        if batch.status == BatchAssessment.Status.PENDING:
            process_batch(batch.id)
        self.assertFalse(AssessmentCase.objects.filter(applicant_reference_digest=services.reference_digest('DELETE-ME')).exists())
        self.assertTrue(AssessmentCase.objects.filter(applicant_reference_digest=services.reference_digest('KEEP-ME')).exists())
