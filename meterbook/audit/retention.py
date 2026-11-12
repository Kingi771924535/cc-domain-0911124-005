import datetime
import json
from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from meterbook.values import fields, key, month, instant, canonical, digest, reject
from meterbook.events import reconcile
from meterbook.contracts import registry

DDL = '''
CREATE TABLE IF NOT EXISTS retention_analyses(analysis_id TEXT PRIMARY KEY,parent_id TEXT,definition TEXT NOT NULL,digest TEXT NOT NULL,payload TEXT NOT NULL,changes TEXT,state TEXT NOT NULL,created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS retention_members(analysis_id TEXT NOT NULL,customer_key TEXT NOT NULL,cohort_month TEXT,segment TEXT,state TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(analysis_id,customer_key));
'''

ACTIVE = ('active', 'corrected')
CLASSES = ('active', 'corrected', 'cancelled', 'excluded', 'unreconciled', 'nonpositive', 'filtered_purpose', 'unidentified')
RECONCILED_STATUSES = ('matched', 'within_tolerance', 'resolved')


def _empty():
    return {name: 0 for name in CLASSES}


def _month_index(value):
    year, index = map(int, value.split('-'))
    return year * 12 + index - 1


def _month_of(index):
    year, remainder = divmod(index, 12)
    return f'{year:04}-{remainder + 1:02}'


def _shift(value, offset):
    return _month_of(_month_index(value) + offset)


def _zone(value):
    if not isinstance(value, str) or not value or len(value) > 100:
        reject('retention_timezone', 'Analysis timezone must be a named IANA zone')
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        reject('retention_timezone', 'Unknown analysis timezone', timezone=value)


def _datetime(value):
    return datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))


def _month_bounds(value, zone):
    year, number = map(int, month(value).split('-'))
    start = datetime.datetime(year, number, 1, tzinfo=zone)
    later = (year + 1, 1) if number == 12 else (year, number + 1)
    end = datetime.datetime(later[0], later[1], 1, tzinfo=zone)
    return start.astimezone(datetime.timezone.utc), end.astimezone(datetime.timezone.utc)


def _business_month(timestamp, zone):
    return _datetime(instant(timestamp)).astimezone(zone).strftime('%Y-%m')


def _ratio(numerator, denominator):
    if not denominator:
        return None
    with localcontext() as context:
        context.prec = 28
        value = Decimal(numerator) / Decimal(denominator)
    return format(value.normalize(), 'f')


def normalize(value):
    fields(value, {'identity_dimensions', 'purposes', 'from_month', 'through_month', 'timezone', 'as_of', 'left_censored'}, {'segment_by'})
    dimensions = value['identity_dimensions']
    if not isinstance(dimensions, list) or not 1 <= len(dimensions) <= 10 or len(set(dimensions)) != len(dimensions):
        reject('retention_identity', 'Customer identity requires one to ten distinct usage dimension names')
    normalized_dimensions = [key(item, 'identity_dimensions') for item in dimensions]
    if 'contract_id' in normalized_dimensions:
        reject('retention_identity', 'Customer identity must come from usage dimensions, never a contract number')
    purposes = value['purposes']
    if not isinstance(purposes, list) or not 1 <= len(purposes) <= 100 or len(set(purposes)) != len(purposes):
        reject('retention_purposes', 'Analysis requires one to one hundred distinct purposes')
    normalized_purposes = [key(item, 'purpose') for item in purposes]
    start = month(value['from_month'])
    end = month(value['through_month'])
    if start > end:
        reject('retention_range', 'Analysis from_month must not exceed through_month')
    if _month_index(end) - _month_index(start) + 1 > 120:
        reject('retention_range', 'Analysis range is limited to one hundred twenty months')
    _zone(value['timezone'])
    as_of = instant(value['as_of'])
    if value['left_censored'] not in {'exclude', 'separate'}:
        reject('retention_left_censored', 'Choose whether left-censored customers are excluded or reported separately')
    segment_by = value.get('segment_by')
    if segment_by is not None and segment_by not in {'region', 'purpose'}:
        reject('retention_segment', 'Segment comparison accepts region or purpose')
    return {'identity_dimensions': normalized_dimensions, 'purposes': normalized_purposes,
            'from_month': start, 'through_month': end, 'timezone': value['timezone'],
            'as_of': as_of, 'left_censored': value['left_censored'], 'segment_by': segment_by}


def _selected(dimensions, names):
    if not isinstance(dimensions, dict):
        return None
    chosen = {name: dimensions[name] for name in names if isinstance(dimensions.get(name), str)}
    return chosen if len(chosen) == len(names) else None


def _customer_key(identity):
    return digest([[name, identity[name]] for name in sorted(identity)])


def _label(identity, names):
    return ' / '.join(identity[name] for name in names)


def _revision(row):
    return max([row['evidence'][side]['revision'] for side in ('provider', 'consumer') if row['evidence'][side]] or [0])


def _fallback_payload(row):
    for side in ('provider', 'consumer'):
        if row['evidence'][side]:
            return row['evidence'][side]['payload']
    return None


def _identity(row, names):
    if row['chosen'] is not None:
        return _selected(row['chosen'].get('dimensions', {}), names)
    candidates = []
    for side in ('provider', 'consumer'):
        leaf = row['evidence'][side]
        if leaf:
            found = _selected(leaf['payload'].get('dimensions', {}), names)
            if found is not None:
                candidates.append(found)
    return candidates[0] if candidates and all(item == candidates[0] for item in candidates) else None


def _classify(row, purposes):
    chosen = row['chosen']
    status = row['status']
    if chosen is None:
        if status == 'cancelled':
            return 'cancelled'
        if status == 'excluded':
            return 'excluded'
        return 'unreconciled'
    if status not in RECONCILED_STATUSES:
        return 'unreconciled'
    if Decimal(chosen['quantity']) <= 0:
        return 'nonpositive'
    if chosen['purpose'] not in purposes:
        return 'filtered_purpose'
    return 'corrected' if _revision(row) > 1 else 'active'


def _record(store, contract_id, usage_id, names, purposes, zone):
    row = reconcile._current(store, contract_id, usage_id, None)
    chosen = row['chosen']
    classification = _classify(row, purposes)
    identity = _identity(row, names)
    if classification in ACTIVE and identity is None:
        classification = 'unidentified'
    payload = chosen if chosen is not None else _fallback_payload(row)
    at = payload['at'] if payload is not None else None
    return {
        'contract_id': contract_id, 'usage_id': usage_id, 'revision': _revision(row),
        'at': at, 'month': _business_month(at, zone) if at else None, 'status': row['status'],
        'classification': classification, 'corrected': _revision(row) > 1,
        'quantity': chosen['quantity'] if chosen is not None else None,
        'purpose': chosen['purpose'] if chosen is not None else None,
        'region': chosen['region'] if chosen is not None else None,
        'dimensions': dict(chosen.get('dimensions', {})) if chosen is not None else {},
        'identity': identity,
        'identity_key': _customer_key(identity) if identity is not None else None,
    }


def _ref(record):
    return {name: record[name] for name in ('contract_id', 'usage_id', 'revision', 'at', 'month',
                                            'classification', 'corrected', 'quantity', 'purpose', 'region')}


def _latest_mature(start, through, as_of, zone):
    as_of_at = _datetime(as_of)
    latest = None
    for index in range(_month_index(start), _month_index(through) + 1):
        candidate = _month_of(index)
        if _month_bounds(candidate, zone)[1] <= as_of_at:
            latest = candidate
    return latest


def _months(records, through):
    return sorted({record['month'] for record in records
                   if record['classification'] in ACTIVE and record['month'] and record['month'] <= through})


def _state(entry, months, latest_mature):
    if latest_mature is None or entry > latest_mature:
        return 'immature'
    if latest_mature in months:
        return 'active'
    if len(months) <= 1:
        return 'never_returned'
    return 'returned'


def _cell(members, entry, target, zone, as_of_at):
    denominator = len(members)
    if _month_bounds(target, zone)[1] > as_of_at or entry > target:
        return {'offset': _month_index(target) - _month_index(entry), 'month': target,
                'denominator': denominator, 'active': None, 'retention': None,
                'continuous_active': None, 'continuous_retention': None,
                'return_after_gap': None, 'never_returned': None, 'immature': True}
    offset = _month_index(target) - _month_index(entry)
    active = continuous = returned = never = 0
    for member in members:
        months = member['months_active']
        intermediate = [_shift(entry, value) for value in range(1, offset)]
        if target in months:
            active += 1
            if all(value in months for value in intermediate):
                continuous += 1
            elif any(value not in months for value in intermediate):
                returned += 1
        if offset and not any(_shift(entry, value) in months for value in range(1, offset + 1)):
            never += 1
    return {'offset': offset, 'month': target, 'denominator': denominator, 'active': active,
            'retention': _ratio(active, denominator), 'continuous_active': continuous,
            'continuous_retention': _ratio(continuous, denominator), 'return_after_gap': returned,
            'never_returned': never, 'immature': False}


def _cells(members, entry, through, zone, as_of):
    as_of_at = _datetime(as_of)
    rows = []
    for offset in range(_month_index(through) - _month_index(entry) + 1):
        rows.append(_cell(members, entry, _shift(entry, offset), zone, as_of_at))
    return rows


def _snapshot(record):
    values = {'region': record['region'], 'purpose': record['purpose']}
    values.update(record['dimensions'] or {})
    return values


def _member(store, identity, names, records, entry, through, zone, as_of, segment_by):
    active = sorted((record for record in records
                     if record['classification'] in ACTIVE and record['month'] and record['month'] <= through),
                    key=lambda record: (record['at'] or '', record['contract_id'], record['usage_id']))
    months = _months(active, through)
    evidence = _empty()
    for record in records:
        if record['month'] and record['month'] <= through:
            evidence[record['classification']] += 1
    first, latest = active[0], active[-1]
    opening, closing = _snapshot(first), _snapshot(latest)
    changed = sorted(name for name in set(opening) | set(closing) if opening.get(name) != closing.get(name))
    latest_mature = _latest_mature(entry, through, as_of, zone)
    return {
        'customer': _label(identity, names), 'customer_key': _customer_key(identity), 'identity': identity,
        'cohort_month': entry, 'left_censored': False,
        'segment_at_entry': opening.get(segment_by) if segment_by else None,
        'segment_latest': closing.get(segment_by) if segment_by else None,
        'segment_changed': bool(segment_by and opening.get(segment_by) != closing.get(segment_by)),
        'dimension_at_entry': opening, 'dimension_latest': closing, 'dimension_changed_fields': changed,
        'entry_at': first['at'], 'entry_usage': {'contract_id': first['contract_id'], 'usage_id': first['usage_id']},
        'months_active': months, 'last_active_month': months[-1],
        'state': _state(entry, months, latest_mature),
        'contracts': [{'contract_id': contract_id, 'state': registry.get(store, contract_id)['state']}
                      for contract_id in sorted({record['contract_id'] for record in records})],
        'evidence': evidence,
        'usage_refs': [_ref(record) for record in records if record['month'] and record['month'] <= through],
    }


def _monthly_counts(members, through, as_of, zone):
    totals = {'mature': 0, 'active': 0, 'returned': 0, 'never_returned': 0, 'immature': 0}
    rows = []
    for member in members:
        latest = _latest_mature(member['cohort_month'], through, as_of, zone)
        state = _state(member['cohort_month'], member['months_active'], latest)
        row = {'customer': member['customer'], 'cohort_month': member['cohort_month'], 'as_of_month': through,
               'state': state, **{name: int(state == name) for name in totals}}
        row['mature'] = int(state != 'immature')
        rows.append(row)
        for name, value in row.items():
            if name in totals:
                totals[name] += value
    return {'totals': totals, 'members': sorted(rows, key=lambda item: (item['customer'], item['cohort_month']))}


def _build(store, definition, records, zone):
    names = definition['identity_dimensions']
    through, as_of, segment_by = definition['through_month'], definition['as_of'], definition['segment_by']
    evidence = _empty()
    for record in records:
        if record['month'] and record['month'] <= through:
            evidence[record['classification']] += 1

    groups = {}
    for record in records:
        if record['identity_key'] is not None:
            groups.setdefault(record['identity_key'], {'identity': record['identity'], 'records': []})['records'].append(record)

    main, left, existing, dormant = [], [], [], []
    out_of_range = []
    unattributed = [record for record in records if record['identity_key'] is None
                    and record['month'] and record['month'] <= through]
    unattributed_evidence = _empty()
    for record in unattributed:
        unattributed_evidence[record['classification']] += 1
    bucket_evidence = {name: _empty() for name in ('members', 'left_censored', 'existing', 'never_activated',
                                                   'out_of_range', 'unattributed')}
    bucket_evidence['unattributed'] = dict(unattributed_evidence)

    def group_evidence(values):
        counts = _empty()
        for record in values:
            if record['month'] and record['month'] <= through:
                counts[record['classification']] += 1
        return counts
    for identity_key in sorted(groups, key=lambda item: (_label(groups[item]['identity'], names), item)):
        group = groups[identity_key]
        active = sorted((record for record in group['records'] if record['classification'] in ACTIVE),
                        key=lambda record: (record['at'] or '', record['contract_id'], record['usage_id']))
        counted = group_evidence(group['records'])
        if not active:
            dormant.append({'customer': _label(group['identity'], names), 'customer_key': identity_key,
                            'evidence': {name: value for name, value in counted.items() if value}})
            for name, value in counted.items():
                bucket_evidence['never_activated'][name] += value
            continue
        entry = active[0]['month']
        if entry > through:
            out_of_range.append({'customer': _label(group['identity'], names), 'customer_key': identity_key,
                                 'first_month': entry,
                                 'evidence': {name: value for name, value in counted.items() if value}})
            for name, value in counted.items():
                bucket_evidence['out_of_range'][name] += value
            continue
        member = _member(store, group['identity'], names, group['records'], entry, through, zone, as_of, segment_by)
        if entry < definition['from_month']:
            existing.append({'customer': member['customer'], 'customer_key': identity_key, 'first_month': entry,
                             'evidence': {name: value for name, value in counted.items() if value}})
            bucket = 'existing'
        elif entry == definition['from_month']:
            member['left_censored'] = True
            left.append(member)
            bucket = 'left_censored'
        else:
            main.append(member)
            bucket = 'members'
        for name, value in counted.items():
            bucket_evidence[bucket][name] += value

    grouped = {}
    for member in main:
        grouped.setdefault(member['cohort_month'], []).append(member)
    cohorts = []
    for entry in sorted(grouped):
        members = grouped[entry]
        cohorts.append({'cohort_month': entry, 'denominator': len(members),
                        'immature_cohort': _month_bounds(entry, zone)[1] > _datetime(as_of),
                        'cells': _cells(members, entry, through, zone, as_of),
                        'members': [member['customer'] for member in sorted(members, key=lambda item: (item['customer'], item['customer_key']))]})

    segments, changes, segment_changes = [], [], []
    if segment_by:
        for segment in sorted({member['segment_at_entry'] for member in main}, key=lambda item: (item is None, item)):
            members = [member for member in main if member['segment_at_entry'] == segment]
            rows = []
            for entry in sorted({member['cohort_month'] for member in members}):
                subset = [member for member in members if member['cohort_month'] == entry]
                rows.append({'cohort_month': entry, 'denominator': len(subset),
                             'changed_dimension': sum(member['segment_changed'] for member in subset),
                             'cells': _cells(subset, entry, through, zone, as_of)})
            segments.append({'segment': segment, 'denominator': len(members),
                             'changed_dimension': sum(member['segment_changed'] for member in members),
                             'members': [member['customer'] for member in sorted(members, key=lambda item: (item['customer'], item['customer_key']))],
                             'cohorts': rows})
        segment_changes = [{'customer': member['customer'], 'customer_key': member['customer_key'],
                            'segment_by': segment_by, 'from': member['segment_at_entry'],
                            'to': member['segment_latest'], 'months_active': member['months_active']}
                           for member in main if member['segment_changed']]

    left_report = {'policy': definition['left_censored'], 'count': len(left),
                   'members': sorted(left, key=lambda item: (item['customer'], item['customer_key'])),
                   'cohorts': []}
    if definition['left_censored'] == 'separate':
        grouped_left = {}
        for member in left:
            grouped_left.setdefault(member['cohort_month'], []).append(member)
        for entry in sorted(grouped_left):
            members = grouped_left[entry]
            left_report['cohorts'].append({'cohort_month': entry, 'denominator': len(members),
                                           'cells': _cells(members, entry, through, zone, as_of),
                                           'members': [member['customer'] for member in sorted(members, key=lambda item: (item['customer'], item['customer_key']))]})

    trace = {name: [] for name in CLASSES if name not in ('active', 'corrected')}
    trace['corrected'] = []
    for record in records:
        row = {'contract_id': record['contract_id'], 'usage_id': record['usage_id'], 'revision': record['revision'],
               'at': record['at'], 'month': record['month'], 'status': record['status'],
               'classification': record['classification'], 'quantity': record['quantity'],
               'purpose': record['purpose'], 'region': record['region'],
               'customer': _label(record['identity'], names) if record['identity'] else None}
        if record['classification'] in trace:
            trace[record['classification']].append(row)
        if record['corrected']:
            trace['corrected'].append({**row, 'corrected': True})
    for name in trace:
        trace[name].sort(key=lambda item: (item['contract_id'], item['usage_id'], item['revision'], item['classification']))

    monthly = _monthly_counts(main, through, as_of, zone)
    return {
        'definition': definition,
        'cohorts': cohorts,
        'segments': segments,
        'dimension_changes': {'segment_by': segment_by,
                              'changed': sum(bool(member['dimension_changed_fields']) for member in main),
                              'changed_members': [{'customer': member['customer'], 'customer_key': member['customer_key'],
                                                   'fields': member['dimension_changed_fields'],
                                                   'at_entry': member['dimension_at_entry'], 'latest': member['dimension_latest']}
                                                  for member in main if member['dimension_changed_fields']],
                              'segment_changed': len(segment_changes), 'segment_changed_members': segment_changes,
                              'segments_frozen_at_entry': bool(segment_by),
                              'note': 'Segment denominators freeze at first effective consumption; later region or purpose changes never move a customer between denominators.'},
        'left_censored': left_report,
        'existing_customers': len(existing),
        'existing': sorted(existing, key=lambda item: (item['customer'], item['first_month'])),
        'never_activated_customers': len(dormant),
        'never_activated': sorted(dormant, key=lambda item: (item['customer'], item['customer_key'])),
        'out_of_range_customers': len(out_of_range),
        'out_of_range': sorted(out_of_range, key=lambda item: (item['customer'], item['first_month'])),
        'evidence': evidence,
        'records_beyond_window': sum(1 for record in records
                                     if not record['month'] or record['month'] > through),
        'status': {'through_month': through, 'customers': monthly['totals'], 'members': monthly['members']},
        'trace': trace,
        'unattributed': {'count': len(unattributed), 'evidence': unattributed_evidence,
                         'records': [_ref(record) for record in sorted(unattributed, key=lambda item: (item['contract_id'], item['usage_id']))]},
        'members': sorted(main, key=lambda item: (item['customer'], item['customer_key'])),
        'analyzed_evidence': bucket_evidence,
        'customer_evidence': {'members': len(main), 'left_censored': len(left),
                              'existing': len(existing), 'never_activated': len(dormant),
                              'out_of_range': len(out_of_range), 'unattributed': len(unattributed)},
        'interpretation': {'activity_rule': 'both_sides_reconciled_positive_quantity_with_selected_purpose',
                           'activity_depends_on_contract_state': False,
                           'contract_pause_is_churn': False,
                           'immature_cells_are_not_zero_filled': True,
                           'left_censored_policy': definition['left_censored'],
                           'customer_identity': 'selected_usage_dimensions_only_never_contract_id',
                           'cross_contract_customer_counted_once': True},
    }


def _result_digest(result):
    return digest({name: value for name, value in result.items() if name != 'digest'})


def analyze(store, definition):
    normalized = normalize(definition)
    zone = _zone(normalized['timezone'])
    rows = store.all('SELECT DISTINCT contract_id,usage_id FROM usage_heads ORDER BY contract_id,usage_id')
    records = [_record(store, row['contract_id'], row['usage_id'], normalized['identity_dimensions'],
                       normalized['purposes'], zone) for row in rows]
    result = _build(store, normalized, records, zone)
    result['digest'] = _result_digest(result)
    return result


def _regroups(before, after):
    old = {member['customer_key']: member for member in before.get('members', [])}
    new = {member['customer_key']: member for member in after.get('members', [])}
    regrouped = []
    for identity_key in sorted(set(old) & set(new)):
        previous, current = old[identity_key], new[identity_key]
        if (previous['cohort_month'], previous.get('segment_at_entry')) != (current['cohort_month'], current.get('segment_at_entry')):
            regrouped.append({'customer': current['customer'], 'customer_key': identity_key,
                              'before': {'cohort_month': previous['cohort_month'], 'segment': previous.get('segment_at_entry')},
                              'after': {'cohort_month': current['cohort_month'], 'segment': current.get('segment_at_entry')}})
    added = [{'customer': new[item]['customer'], 'customer_key': item, 'cohort_month': new[item]['cohort_month'],
              'segment': new[item].get('segment_at_entry')} for item in sorted(set(new) - set(old))]
    removed = [{'customer': old[item]['customer'], 'customer_key': item, 'cohort_month': old[item]['cohort_month'],
                'segment': old[item].get('segment_at_entry')} for item in sorted(set(old) - set(new))]
    appearances = [{'customer': new[item]['customer'], 'customer_key': item,
                    'before': old[item]['months_active'], 'after': new[item]['months_active']}
                   for item in sorted(set(old) & set(new)) if old[item]['months_active'] != new[item]['months_active']]
    changed_cells = []
    for cohort in after.get('cohorts', []):
        previous = next((row for row in before.get('cohorts', []) if row['cohort_month'] == cohort['cohort_month']), None)
        if previous is None:
            continue
        for left, right in zip(previous['cells'], cohort['cells']):
            names = ('denominator', 'active', 'continuous_active', 'never_returned')
            if any(left[name] != right[name] for name in names):
                changed_cells.append({'cohort_month': cohort['cohort_month'], 'month': right['month'],
                                      'before': {name: left[name] for name in names},
                                      'after': {name: right[name] for name in names}})
    return {'regrouped': regrouped, 'added': added, 'removed': removed, 'appearances': appearances,
            'cells_changed': changed_cells}


class Retention:
    def __init__(self, store):
        self.store = store
        if store.depth:
            reject('retention_transaction', 'Initialize retention analysis outside transactions')
        store.db.executescript(DDL)

    def analyze(self, definition):
        return analyze(self.store, definition)

    def save(self, analysis_id, definition):
        key(analysis_id)
        with self.store.atomic():
            existing = self.store.one('SELECT * FROM retention_analyses WHERE analysis_id=?', (analysis_id,))
            if existing:
                if json.loads(existing['definition']) != normalize(definition):
                    reject('retention_exists', 'Retention analysis identifier binds another definition')
                return self.get(analysis_id)
            result = analyze(self.store, definition)
            self._insert(analysis_id, None, result, None)
            return self.get(analysis_id)

    def _insert(self, analysis_id, parent_id, result, changes):
        self.store.execute('INSERT INTO retention_analyses VALUES(?,?,?,?,?,?,\'active\',?)',
                           (analysis_id, parent_id, canonical(result['definition']), result['digest'],
                            canonical(result), canonical(changes) if changes is not None else None, self.store.clock()))
        for member in result['members']:
            self.store.execute('INSERT INTO retention_members VALUES(?,?,?,?,?,?)',
                               (analysis_id, member['customer_key'], member['cohort_month'],
                                member.get('segment_at_entry'), member['state'], canonical(member)))

    def get(self, analysis_id):
        row = self.store.one('SELECT * FROM retention_analyses WHERE analysis_id=?', (analysis_id,))
        if row is None:
            reject('retention_missing', 'Retention analysis does not exist')
        payload = json.loads(row['payload'])
        if _result_digest(payload) != row['digest']:
            reject('retention_corrupt', 'Retention analysis checksum differs')
        stored = {}
        for item in self.store.all('SELECT payload FROM retention_members WHERE analysis_id=? ORDER BY customer_key', (analysis_id,)):
            member = json.loads(item['payload'])
            stored[member['customer_key']] = member
        if stored != {member['customer_key']: member for member in payload['members']}:
            reject('retention_member_corrupt', 'Stored member whereabouts differ from the analysis')
        row['payload'] = payload
        row['definition'] = json.loads(row['definition'])
        row['changes'] = json.loads(row['changes']) if row['changes'] else None
        row['fresh'] = analyze(self.store, row['definition'])['digest'] == row['digest']
        return row

    def members(self, analysis_id):
        self.get(analysis_id)
        rows = self.store.all('SELECT * FROM retention_members WHERE analysis_id=? ORDER BY customer_key', (analysis_id,))
        for row in rows:
            row['payload'] = json.loads(row['payload'])
        return rows

    def listing(self):
        return [self.get(row['analysis_id']) for row in
                self.store.all('SELECT analysis_id FROM retention_analyses ORDER BY created_at,analysis_id')]

    def rebuild(self, analysis_id, new_analysis_id):
        key(new_analysis_id)
        with self.store.atomic():
            parent = self.get(analysis_id)
            if self.store.one('SELECT analysis_id FROM retention_analyses WHERE analysis_id=?', (new_analysis_id,)):
                reject('retention_exists', 'Retention analysis identifier already exists')
            result = analyze(self.store, parent['definition'])
            changes = _regroups(parent['payload'], result)
            self._insert(new_analysis_id, analysis_id, result, changes)
            self.store.log('retention.rebuilt', {'analysis_id': new_analysis_id, 'parent': analysis_id,
                                                  'regrouped': len(changes['regrouped'])})
            return self.get(new_analysis_id)

    def export(self, analysis_id):
        row = self.get(analysis_id)
        payload = {'format': 'meterbook-retention-analysis', 'version': 1, 'analysis_id': analysis_id,
                   'definition': row['definition'], 'result': row['payload'], 'changes': row['changes']}
        return {'payload': payload, 'sha256': digest(payload)}

    def verify_export(self, envelope):
        fields(envelope, {'payload', 'sha256'})
        if digest(envelope['payload']) != envelope['sha256']:
            reject('retention_export_digest', 'Retention export checksum differs')
        payload = envelope['payload']
        fields(payload, {'format', 'version', 'analysis_id', 'definition', 'result', 'changes'})
        if payload['format'] != 'meterbook-retention-analysis' or payload['version'] != 1:
            reject('retention_export_format', 'Unsupported retention export format')
        result = payload['result']
        if _result_digest(result) != result.get('digest'):
            reject('retention_export_manifest', 'Retention result checksum differs')
        definition = normalize(payload['definition'])
        zone = _zone(definition['timezone'])
        members = result['members']
        for member in members:
            recomputed = _empty()
            for ref in member['usage_refs']:
                recomputed[ref['classification']] += 1
            if recomputed != member['evidence']:
                reject('retention_export_evidence', 'Member evidence does not match usage references', customer=member['customer'])
            if _months(member['usage_refs'], definition['through_month']) != member['months_active']:
                reject('retention_export_evidence', 'Member active months differ from usage references', customer=member['customer'])
            latest_mature = _latest_mature(member['cohort_month'], definition['through_month'], definition['as_of'], zone)
            if member['state'] != _state(member['cohort_month'], member['months_active'], latest_mature):
                reject('retention_export_evidence', 'Member state differs from usage references', customer=member['customer'])
        totals = _empty()
        for name, counts in result['analyzed_evidence'].items():
            for label, value in counts.items():
                totals[label] += value
        if totals != result['evidence']:
            reject('retention_export_evidence', 'Analysis evidence does not reconcile to customers')
        for bucket, label in ((members, 'members'), (result['left_censored']['members'], 'left_censored'),
                              (result['existing'], 'existing'), (result['out_of_range'], 'out_of_range'),
                              (result['never_activated'], 'never_activated')):
            computed = _empty()
            for member in bucket:
                for name, value in member['evidence'].items():
                    computed[name] += value
            if computed != result['analyzed_evidence'][label]:
                reject('retention_export_evidence', 'Bucket evidence differs from listed members', bucket=label)
        computed = _empty()
        for ref in result['unattributed']['records']:
            computed[ref['classification']] += 1
        if computed != result['analyzed_evidence']['unattributed']:
            reject('retention_export_evidence', 'Unattributed evidence differs from listed records')
        for cohort in result['cohorts']:
            subset = [member for member in members if member['cohort_month'] == cohort['cohort_month']]
            if cohort['denominator'] != len(subset):
                reject('retention_export_numbers', 'Cohort denominator differs from member evidence', cohort=cohort['cohort_month'])
            if _cells(subset, cohort['cohort_month'], definition['through_month'], zone, definition['as_of']) != cohort['cells']:
                reject('retention_export_numbers', 'Cohort cells differ from member evidence', cohort=cohort['cohort_month'])
        for segment in result['segments']:
            subset = [member for member in members if member.get('segment_at_entry') == segment['segment']]
            if segment['denominator'] != len(subset):
                reject('retention_export_numbers', 'Segment denominator differs from member evidence', segment=segment['segment'])
            if segment['changed_dimension'] != sum(member['segment_changed'] for member in subset):
                reject('retention_export_numbers', 'Segment dimension change count differs from members', segment=segment['segment'])
            rows = []
            for entry in sorted({member['cohort_month'] for member in subset}):
                subsubset = [member for member in subset if member['cohort_month'] == entry]
                rows.append({'cohort_month': entry, 'denominator': len(subsubset),
                             'changed_dimension': sum(member['segment_changed'] for member in subsubset),
                             'cells': _cells(subsubset, entry, definition['through_month'], zone, definition['as_of'])})
            if rows != segment['cohorts']:
                reject('retention_export_numbers', 'Segment cohorts differ from members', segment=segment['segment'])
        if result['dimension_changes']['changed'] != sum(bool(member['dimension_changed_fields']) for member in members):
            reject('retention_export_numbers', 'Dimension change count differs from members')
        if result['dimension_changes']['segment_changed'] != sum(member['segment_changed'] for member in members):
            reject('retention_export_numbers', 'Segment change count differs from members')
        if result['status']['customers'] != _monthly_counts(members, definition['through_month'], definition['as_of'], zone)['totals']:
            reject('retention_export_numbers', 'Customer state summary differs from members')
        if result['left_censored']['count'] != len(result['left_censored']['members']):
            reject('retention_export_numbers', 'Left-censored count differs from member evidence')
        if any(not member['left_censored'] for member in result['left_censored']['members']):
            reject('retention_export_evidence', 'Left-censored member is not marked left-censored')
        if any(member['cohort_month'] != definition['from_month'] for member in result['left_censored']['members']):
            reject('retention_export_evidence', 'Left-censored member is not in the boundary cohort')
        return {'integrity': True, 'numbers_match_customer_evidence': True,
                'analysis_id': payload['analysis_id'], 'members': len(members),
                'left_censored': result['left_censored']['count'],
                'authentication': 'unsigned_local_evidence', 'live_status_checked': False}
