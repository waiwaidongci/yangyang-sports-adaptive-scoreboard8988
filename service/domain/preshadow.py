"""Pre-event shadow evaluation of the active edition against staged candidates.

Operators pick the active version plus up to two candidate editions. Each
evaluation uses only the frames and announcement feedback that had arrived by
the requested cutoff, and is stored once per event. Re-running the same event
reads the original record back instead of creating another one.
"""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import editions, live_sources, strategy
from .editions import identifier, integer

ACTIONS = dict(shadow='run-pre-event-shadow-evaluation',
               read='read-pre-event-shadow-evaluation')
RISK_HOLD = 'hold_candidate'
RISK_BORNE = 'risk_borne_by_segment'
RISK_NONE = 'none'


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS pre_event_evaluation(
        event TEXT PRIMARY KEY, scope TEXT NOT NULL, cutoff INTEGER NOT NULL,
        active_edition INTEGER NOT NULL, edition_set TEXT NOT NULL,
        watermark TEXT NOT NULL, request_hash TEXT NOT NULL, result TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')


def collect_contexts(db, scope, cutoff):
    """Return the distinct decision contexts already stored for the event."""
    contexts, order = {}, []
    rows = db.execute('''SELECT receipt, result FROM dispatch_receipt
        WHERE scope=? AND at<=? ORDER BY seq''', (scope, cutoff))
    for row in rows:
        result = json.loads(row['result'])
        ask = result['request_input'] if 'request_input' in result else None
        if ask is None:
            raise ServiceError(409, 'missing_decision_context',
                               'Stored decision receipts must retain their request context')
        fingerprint = payload_hash(ask)
        if fingerprint not in contexts:
            contexts[fingerprint] = ask
            order.append(fingerprint)
    if not contexts:
        raise ServiceError(409, 'no_evidence',
                           'Stage at least one announcement decision before the cutoff')
    return [contexts[key] for key in order]


def source_snapshot(db, scope, cutoff, ttl):
    states = {}
    rows = db.execute('SELECT DISTINCT item FROM source_binding WHERE scope=? ORDER BY item', (scope,))
    for (key,) in rows:
        states[key] = live_sources.view(db, scope, key, cutoff, ttl)
    return states


def late_evidence(db, scope, cutoff):
    """Frames and feedback corrections that arrived after the cutoff."""
    frames = db.execute('''SELECT item, generation, sequence, at, arrived, status
        FROM live_frame WHERE scope=? AND arrived>?
        ORDER BY arrived, item, sequence''', (scope, cutoff))
    feedback = db.execute('''SELECT o.event, o.receipt, o.label, o.received
        FROM outcome o JOIN dispatch_receipt r ON r.receipt=o.receipt
        WHERE r.scope=? AND o.received>? ORDER BY o.received, o.event''', (scope, cutoff))
    return {'frames': [dict(row) for row in frames],
            'feedback': [dict(row) for row in feedback]}


def feedback_rates(db, scope, cutoff):
    rows = db.execute('''SELECT r.segment, r.item, o.label, count(*) AS visits
        FROM dispatch_receipt r LEFT JOIN outcome o
            ON o.receipt=r.receipt AND o.received<=?
        WHERE r.scope=? AND r.at<=? AND r.item IS NOT NULL
        GROUP BY r.segment, r.item, o.label''', (cutoff, scope, cutoff))
    stats = {}
    for row in rows:
        bucket = stats.setdefault(row['segment'], {}).setdefault(
            row['item'], {'announcement_read': 0, 'announcement_delayed': 0, 'pending': 0})
        bucket[row['label'] or 'pending'] += row['visits']
    return stats


def playability(edition_view, ask, sources):
    for key, config in edition_view['entries'].items():
        state = sources.get(key, {'state': 'unbound', 'generation': None, 'values': {}})
        if strategy.suitability(config, state, ask) is not None:
            return True
    return False


def score_edition(number, edition_view, contexts, sources, current_playable, feedback):
    playable, lost, per_segment = set(), [], []
    for ask in contexts:
        segment = ask['segment']
        ok = playability(edition_view, ask, sources)
        if ok:
            playable.add(segment)
        if current_playable.get(segment) and not ok:
            lost.append(segment)
        per_segment.append({'segment': segment, 'playable': ok})
    total = len(contexts)
    coverage = len(playable) / total
    reads = delays = 0
    for segment_stats in feedback.values():
        for item, counters in segment_stats.items():
            if item in edition_view['entries']:
                reads += counters['announcement_read']
                delays += counters['announcement_delayed']
    read_rate = (reads + 1) / (reads + delays + 2)
    return {'edition': number, 'name': edition_view['name'],
            'score': round(0.6 * coverage + 0.4 * read_rate, 5),
            'coverage': round(coverage, 5), 'read_rate': round(read_rate, 5),
            'playable_segments': sorted(playable), 'lost_segments': sorted(lost),
            'segments': per_segment,
            'feedback': {'announcement_read': reads, 'announcement_delayed': delays}}


def risk_decision(lost, playable_now, threshold):
    if not lost:
        return RISK_NONE, sorted(lost)
    ratio = len(lost) / playable_now
    if ratio > threshold / 100:
        return RISK_HOLD, sorted(lost)
    return RISK_BORNE, sorted(lost)


def run(db, data):
    event = identifier(data['event'], 'event')
    scope = identifier(data['scope'], 'scope')
    cutoff = integer(data['cutoff'], 'cutoff')
    chosen = data['editions']
    if not isinstance(chosen, list) or not 2 <= len(chosen) <= 3:
        raise ValueError('editions must contain the active edition and up to two candidates')
    numbers = [integer(value, 'editions', 1) for value in chosen]
    if len(set(numbers)) != len(numbers):
        raise ValueError('editions require unique edition numbers')
    threshold = integer(data.get('risk_threshold_pct', 25), 'risk_threshold_pct', 0, 100)
    accept_risk = data.get('accept_risk', False)
    if type(accept_risk) is not bool:
        raise ValueError('accept_risk must be boolean')

    existing = db.execute('SELECT result FROM pre_event_evaluation WHERE event=?', (event,)).fetchone()
    if existing is not None:
        return {**json.loads(existing['result']), 'replayed': True}

    head = editions.active(db, required=False)
    if head['edition'] is None:
        raise ServiceError(409, 'no_active_edition', 'There is no active edition')
    if head['edition'] not in numbers:
        raise ServiceError(422, 'active_edition_required',
                           'editions must include the currently active edition')
    try:
        views = {number: editions.get(db, number) for number in numbers}
    except ServiceError as exc:
        if exc.code == 'unknown_edition':
            raise ServiceError(422, exc.code, exc.args[0] if exc.args else str(exc)) from exc
        raise
    contexts = collect_contexts(db, scope, cutoff)
    sources = source_snapshot(db, scope, cutoff, head['ttl'])
    feedback = feedback_rates(db, scope, cutoff)
    watermark = live_sources.watermark(db, scope)

    current_view = views[head['edition']]
    current_playable = {ask['segment']: playability(current_view, ask, sources) for ask in contexts}
    playable_now = sum(1 for ok in current_playable.values() if ok)
    if playable_now == 0:
        raise ServiceError(409, 'no_evidence',
                           'The active edition has no playable picture for any stored segment')
    report = []
    for number in numbers:
        scored = score_edition(number, views[number], contexts, sources, current_playable, feedback)
        decision, lost = risk_decision(set(scored['lost_segments']), playable_now, threshold)
        if decision == RISK_HOLD and accept_risk and number != head['edition']:
            decision = RISK_BORNE
        scored['risk'] = decision
        scored['risk_segments'] = lost
        report.append(scored)

    ranking = sorted(report, key=lambda row: (-row['score'], row['edition']))
    held = {row['edition'] for row in report if row['risk'] == RISK_HOLD}
    available = [row for row in ranking if row['edition'] not in held]
    recommended = available[0] if available else next(
        row for row in ranking if row['edition'] == head['edition'])
    result = {
        'event': event, 'scope': scope, 'cutoff': cutoff,
        'evaluation_key': payload_hash({'event': event, 'scope': scope, 'editions': numbers}),
        'active_edition': head['edition'], 'active_epoch': head['epoch'],
        'editions': numbers, 'risk_threshold_pct': threshold,
        'watermark': watermark,
        'evidence_segments': sorted({ask['segment'] for ask in contexts}),
        'deferred_evidence': late_evidence(db, scope, cutoff),
        'recommendation': {'edition': recommended['edition'], 'name': recommended['name'],
                           'reason': 'highest_score_with_held_candidates_excluded'},
        'results': ranking,
        'replayed': False,
    }
    db.execute('''INSERT INTO pre_event_evaluation
        (event,scope,cutoff,active_edition,edition_set,watermark,request_hash,result)
        VALUES(?,?,?,?,?,?,?,?)''',
               (event, scope, cutoff, head['edition'], encode(numbers), watermark,
                payload_hash({'cutoff': cutoff, 'editions': numbers,
                              'risk_threshold_pct': threshold, 'accept_risk': accept_risk}),
                encode(result)))
    return result


def read(db, data):
    event = identifier(data['event'], 'event')
    row = db.execute('SELECT result FROM pre_event_evaluation WHERE event=?', (event,)).fetchone()
    if row is None:
        raise ServiceError(404, 'unknown_evaluation',
                           'No pre-event shadow evaluation exists for this event')
    return json.loads(row['result'])
