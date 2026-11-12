import copy
from tests.support import Case, definition
from meterbook.contracts import registry, rates
from meterbook.events import receiver, disputes, reconcile
from meterbook.audit import retention
from meterbook.values import canonical, digest


def tariff():
    return {'tiers': [{'up_to': None, 'unit_price': '1'}]}


def usage(at, customer='acme', quantity='10', purpose='research', region='CN', dimensions=None):
    values = {'customer': customer} if dimensions is None else dimensions
    return {'meter': 'records', 'at': at, 'quantity': quantity, 'purpose': purpose, 'region': region, 'dimensions': values}


class RetentionCase(Case):
    def setUp(self):
        super().setUp()
        registry.revise(self.store, 'contract-a', 1, definition(valid_from='2025-01-01T00:00:00Z', purposes=['research', 'commercial'], regions=['CN', 'US']), 'retention dimensions')
        registry.create(self.store, 'contract-b', 'provider-b', 'consumer-b', 'CNY', definition())
        rates.add(self.store, 'rate-b', 'contract-b', 'records', '2026-01-01T00:00:00Z', '2027-01-01T00:00:00Z', tariff())
        self.sequence = {'contract-a': {'provider': 0, 'consumer': 0}, 'contract-b': {'provider': 0, 'consumer': 0}}

    def send(self, contract_id, side, usage_id, revision, action='report', body=None, reason='late correction'):
        self.sequence[contract_id][side] += 1
        value = {'event_id': f'{contract_id}-{side}-{self.sequence[contract_id][side]}', 'contract_id': contract_id,
                 'side': side, 'sequence': self.sequence[contract_id][side], 'usage_id': usage_id,
                 'revision': revision, 'action': action}
        if body is not None:
            value['usage'] = body
        if action != 'report':
            value['reason'] = reason
        receiver.receive(self.store, value)
        receiver.drain(self.store, contract_id, side)

    def consumption(self, contract_id, usage_id, at, customer, sides=('provider', 'consumer'), **changes):
        body = usage(at, customer, **changes)
        for side in sides:
            self.send(contract_id, side, usage_id, 1, body=body)

    def definition(self, **changes):
        result = {'identity_dimensions': ['customer'], 'purposes': ['research'],
                  'from_month': '2025-12', 'through_month': '2026-12', 'timezone': 'UTC',
                  'as_of': '2026-11-12T00:00:00Z', 'left_censored': 'exclude'}
        result.update(changes)
        return result


class Identity(RetentionCase):
    def test_customer_dimension_never_contract_and_cross_contract_once(self):
        self.consumption('contract-a', 'a1', '2026-02-10T12:00:00Z', 'acme')
        self.consumption('contract-a', 'a2', '2026-03-10T12:00:00Z', 'acme')
        self.consumption('contract-b', 'a3', '2026-04-10T12:00:00Z', 'acme')
        result = retention.analyze(self.store, self.definition(from_month='2026-01', through_month='2026-06'))
        self.assertEqual(len(result['members']), 1)
        member = result['members'][0]
        self.assertEqual(member['customer'], 'acme')
        self.assertEqual(member['months_active'], ['2026-02', '2026-03', '2026-04'])
        self.assertEqual([row['contract_id'] for row in member['contracts']], ['contract-a', 'contract-b'])
        self.assertEqual(result['evidence']['active'], 3)
        self.error('retention_identity', retention.analyze, self.store,
                   self.definition(identity_dimensions=['contract_id']))

    def test_usage_without_selected_dimension_is_unattributed(self):
        self.consumption('contract-a', 'a1', '2026-02-10T12:00:00Z', 'acme')
        self.consumption('contract-a', 'anonymous', '2026-03-10T12:00:00Z', 'ignored', dimensions={})
        result = retention.analyze(self.store, self.definition(from_month='2026-01', through_month='2026-06'))
        self.assertEqual(result['unattributed']['count'], 1)
        self.assertEqual(result['unattributed']['evidence']['unidentified'], 1)
        self.assertEqual(result['trace']['unidentified'][0]['usage_id'], 'anonymous')
        self.assertEqual(len(result['members']), 1)

    def test_segment_frozen_at_entry_and_dimension_changes_reported(self):
        self.consumption('contract-a', 'a1', '2026-02-10T12:00:00Z', 'acme', region='CN')
        self.consumption('contract-a', 'a2', '2026-03-10T12:00:00Z', 'acme', region='US')
        self.consumption('contract-a', 'a3', '2026-02-11T12:00:00Z', 'beta', region='CN')
        result = retention.analyze(self.store, self.definition(from_month='2026-01', through_month='2026-06', segment_by='region'))
        segments = {row['segment']: row for row in result['segments']}
        self.assertEqual(segments['CN']['denominator'], 2)
        self.assertNotIn('US', segments)
        self.assertEqual(segments['CN']['changed_dimension'], 1)
        changes = result['dimension_changes']
        self.assertEqual(changes['changed'], 1)
        self.assertEqual(changes['changed_members'][0]['customer'], 'acme')
        self.assertEqual(changes['changed_members'][0]['fields'], ['region'])
        frozen = changes['segment_changed_members'][0]
        self.assertEqual((frozen['from'], frozen['to']), ('CN', 'US'))
        self.assertEqual([member['cohort_month'] for member in result['members'] if member['customer'] == 'acme'], ['2026-02'])


class Activity(RetentionCase):
    def test_only_positive_reconciled_selected_purpose_counts(self):
        self.consumption('contract-a', 'active', '2026-02-10T12:00:00Z', 'acme')
        self.consumption('contract-a', 'commercial', '2026-02-11T12:00:00Z', 'acme', purpose='commercial')
        self.consumption('contract-a', 'zero', '2026-02-12T12:00:00Z', 'acme', quantity='0')
        self.consumption('contract-a', 'unreconciled', '2026-02-13T12:00:00Z', 'acme', sides=('provider',))
        self.consumption('contract-a', 'cancelled', '2026-02-14T12:00:00Z', 'acme')
        for side in ('provider', 'consumer'):
            self.send('contract-a', side, 'cancelled', 2, action='cancel')
        self.consumption('contract-a', 'excluded', '2026-02-15T12:00:00Z', 'acme')
        evidence = digest(reconcile.pair(self.store, 'contract-a', 'excluded'))
        disputes.decide(self.store, 'contract-a', 'excluded', 0, evidence, {'action': 'exclude'}, 'approver', 'not billable')
        result = retention.analyze(self.store, self.definition(from_month='2026-01', through_month='2026-06'))
        self.assertEqual(result['evidence'], {'active': 1, 'corrected': 0, 'cancelled': 1, 'excluded': 1,
                                              'unreconciled': 1, 'nonpositive': 1, 'filtered_purpose': 1, 'unidentified': 0})
        self.assertEqual(result['members'][0]['months_active'], ['2026-02'])
        self.assertEqual(result['trace']['cancelled'][0]['usage_id'], 'cancelled')
        self.assertEqual(result['trace']['unreconciled'][0]['status'], 'disputed')
        self.assertEqual(result['trace']['filtered_purpose'][0]['purpose'], 'commercial')

    def test_late_correction_moves_entry_month(self):
        self.consumption('contract-a', 'a1', '2026-03-05T12:00:00Z', 'acme')
        corrected = usage('2026-02-05T12:00:00Z', 'acme')
        for side in ('provider', 'consumer'):
            self.send('contract-a', side, 'a1', 2, action='correct', body=corrected)
        result = retention.analyze(self.store, self.definition(from_month='2026-01', through_month='2026-06'))
        self.assertEqual(result['members'][0]['cohort_month'], '2026-02')
        self.assertEqual(result['members'][0]['months_active'], ['2026-02'])
        self.assertEqual(result['trace']['corrected'][0]['classification'], 'corrected')

    def test_business_timezone_splits_months(self):
        self.consumption('contract-a', 'a1', '2026-11-30T16:30:00Z', 'acme')
        shanghai = retention.analyze(self.store, self.definition(from_month='2026-01', through_month='2026-12',
                                                                 timezone='Asia/Shanghai', as_of='2027-01-10T00:00:00Z'))
        utc = retention.analyze(self.store, self.definition(from_month='2026-01', through_month='2026-12',
                                                            timezone='UTC', as_of='2027-01-10T00:00:00Z'))
        self.assertEqual(shanghai['members'][0]['cohort_month'], '2026-12')
        self.assertEqual(utc['members'][0]['cohort_month'], '2026-11')
        self.error('retention_timezone', retention.analyze, self.store,
                   self.definition(timezone='Mars/Olympus'))


class Observation(RetentionCase):
    def test_exact_numerators_continuous_gap_and_never_returned(self):
        self.consumption('contract-a', 'a1', '2026-02-10T12:00:00Z', 'acme')
        self.consumption('contract-a', 'a2', '2026-04-10T12:00:00Z', 'acme')
        self.consumption('contract-a', 'b1', '2026-02-11T12:00:00Z', 'beta')
        self.consumption('contract-a', 'b2', '2026-03-11T12:00:00Z', 'beta')
        self.consumption('contract-a', 'c1', '2026-02-12T12:00:00Z', 'gamma')
        result = retention.analyze(self.store, self.definition(from_month='2026-01', through_month='2026-11'))
        cohort = next(row for row in result['cohorts'] if row['cohort_month'] == '2026-02')
        self.assertEqual(cohort['denominator'], 3)
        february, march, april = cohort['cells'][:3]
        self.assertEqual((february['active'], february['denominator'], february['retention']), (3, 3, '1'))
        self.assertEqual((march['active'], march['denominator'], march['retention']), (1, 3, '0.3333333333333333333333333333'))
        self.assertEqual(march['never_returned'], 2)
        self.assertEqual((april['active'], april['continuous_active'], april['return_after_gap']), (1, 0, 1))
        self.assertEqual(result['status']['customers'], {'mature': 3, 'active': 0, 'returned': 2,
                                                         'never_returned': 1, 'immature': 0})

    def test_immature_cells_are_null_not_zero(self):
        self.consumption('contract-a', 'a1', '2026-11-10T12:00:00Z', 'acme')
        result = retention.analyze(self.store, self.definition(from_month='2026-01', through_month='2026-12'))
        cohort = next(row for row in result['cohorts'] if row['cohort_month'] == '2026-11')
        self.assertTrue(cohort['immature_cohort'])
        for cell in cohort['cells']:
            self.assertTrue(cell['immature'])
            self.assertEqual(cell['denominator'], 1)
            self.assertIsNone(cell['active'])
            self.assertIsNone(cell['retention'])
            self.assertIsNone(cell['continuous_retention'])
            self.assertIsNone(cell['never_returned'])
        self.assertTrue(result['interpretation']['immature_cells_are_not_zero_filled'])

    def test_left_censored_policy_is_explicit(self):
        self.consumption('contract-a', 'old', '2025-11-10T12:00:00Z', 'legacy')
        self.consumption('contract-a', 'boundary', '2026-01-10T12:00:00Z', 'boundary')
        self.consumption('contract-a', 'new', '2026-02-10T12:00:00Z', 'new')
        excluded = retention.analyze(self.store, self.definition(from_month='2026-01', through_month='2026-06', left_censored='exclude'))
        self.assertEqual(excluded['left_censored']['count'], 1)
        self.assertEqual([row['customer'] for row in excluded['members']], ['new'])
        self.assertEqual(excluded['existing_customers'], 1)
        separated = retention.analyze(self.store, self.definition(from_month='2026-01', through_month='2026-06', left_censored='separate'))
        self.assertEqual(separated['left_censored']['members'][0]['customer'], 'boundary')
        self.assertEqual(len(separated['left_censored']['cohorts']), 1)
        self.assertEqual(separated['left_censored']['cohorts'][0]['denominator'], 1)
        self.error('retention_left_censored', retention.analyze, self.store,
                   self.definition(left_censored='ignore'))

    def test_contract_pause_and_close_are_not_churn(self):
        self.consumption('contract-a', 'a1', '2026-01-10T12:00:00Z', 'acme')
        self.consumption('contract-a', 'a2', '2026-02-10T12:00:00Z', 'acme')
        self.app.calendar.open('contract-a', '2026-02')
        self.app.calendar.hold('contract-a', '2026-02', 1, 'approver', 'billing paused')
        registry.close(self.store, 'contract-a', 2, 'agreement ended')
        self.consumption('contract-a', 'a3', '2026-04-10T12:00:00Z', 'acme')
        result = retention.analyze(self.store, self.definition(from_month='2025-12', through_month='2026-11'))
        member = result['members'][0]
        self.assertEqual(member['months_active'], ['2026-01', '2026-02', '2026-04'])
        self.assertEqual(member['state'], 'returned')
        self.assertEqual(member['contracts'], [{'contract_id': 'contract-a', 'state': 'closed'}])
        self.assertFalse(result['interpretation']['contract_pause_is_churn'])
        self.assertFalse(result['interpretation']['activity_depends_on_contract_state'])


class Persistence(RetentionCase):
    def setup_scenario(self):
        self.consumption('contract-a', 'a1', '2026-02-10T12:00:00Z', 'acme')
        self.consumption('contract-a', 'a2', '2026-03-10T12:00:00Z', 'acme')
        self.consumption('contract-a', 'b1', '2026-02-11T12:00:00Z', 'beta')
        self.consumption('contract-a', 'b2', '2026-04-11T12:00:00Z', 'beta')
        self.consumption('contract-a', 'c1', '2026-03-12T12:00:00Z', 'gamma')

    def test_saved_analysis_members_and_rebuild_after_late_correction(self):
        self.setup_scenario()
        saved = self.app.retention.save('v1', self.definition(from_month='2026-01', through_month='2026-11', segment_by='region'))
        self.assertEqual([row['customer'] for row in saved['payload']['members']], ['acme', 'beta', 'gamma'])
        self.assertEqual([row['payload']['cohort_month'] for row in self.app.retention.members('v1')], ['2026-02', '2026-02', '2026-03'])
        corrected = usage('2026-02-05T12:00:00Z', 'gamma', dimensions={'customer': 'gamma'})
        evidence = digest(reconcile.pair(self.store, 'contract-a', 'c1'))
        disputes.decide(self.store, 'contract-a', 'c1', 0, evidence, {'action': 'accept', 'usage': corrected}, 'approver', 'entry month corrected')
        self.assertFalse(self.app.retention.get('v1')['fresh'])
        rebuilt = self.app.retention.rebuild('v1', 'v2')
        self.assertEqual(rebuilt['parent_id'], 'v1')
        self.assertEqual([row['after'] for row in rebuilt['changes']['regrouped']],
                         [{'cohort_month': '2026-02', 'segment': 'CN'}])
        self.assertEqual(rebuilt['changes']['regrouped'][0]['customer'], 'gamma')
        self.assertEqual(rebuilt['changes']['regrouped'][0]['before']['cohort_month'], '2026-03')
        self.assertGreaterEqual(len(rebuilt['changes']['cells_changed']), 1)

    def test_export_reconciles_numbers_to_customer_evidence(self):
        self.setup_scenario()
        self.app.retention.save('saved', self.definition(from_month='2026-01', through_month='2026-11', segment_by='region'))
        exported = self.app.retention.export('saved')
        verified = self.app.retention.verify_export(exported)
        self.assertTrue(verified['integrity'])
        self.assertTrue(verified['numbers_match_customer_evidence'])
        self.assertFalse(verified['live_status_checked'])
        tampered = copy.deepcopy(exported)
        tampered['payload']['result']['cohorts'][0]['cells'][1]['active'] = 0
        tampered['payload']['result']['digest'] = retention._result_digest(tampered['payload']['result'])
        tampered['sha256'] = digest(tampered['payload'])
        self.error('retention_export_numbers', self.app.retention.verify_export, tampered)
        altered = copy.deepcopy(exported)
        altered['payload']['result']['members'][0]['usage_refs'].pop()
        altered['payload']['result']['digest'] = retention._result_digest(altered['payload']['result'])
        altered['sha256'] = digest(altered['payload'])
        self.error('retention_export_evidence', self.app.retention.verify_export, altered)
        self.store.execute("UPDATE retention_members SET payload=? WHERE analysis_id='saved' AND customer_key=?",
                           (canonical({**exported['payload']['result']['members'][0], 'state': 'active'}),
                            exported['payload']['result']['members'][0]['customer_key']))
        self.error('retention_member_corrupt', self.app.retention.get, 'saved')

    def test_saved_definition_is_immutable(self):
        self.app.retention.save('saved', self.definition(from_month='2026-01', through_month='2026-11'))
        changed = self.definition(from_month='2026-01', through_month='2026-11', purposes=['commercial'])
        self.error('retention_exists', self.app.retention.save, 'saved', changed)
        self.error('retention_missing', self.app.retention.get, 'absent')
