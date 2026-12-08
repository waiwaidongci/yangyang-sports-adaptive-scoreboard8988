from copy import deepcopy
import unittest

from service.errors import ServiceError
from tests.test_operator import OperatorSetup


class PreEventShadowTests(OperatorSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.prepare()
        self.feed()
        # First stored decision context: the fixture segment, won by track-board.
        self.first = self.invoke('decide', self.request)
        # Second segment needs more caption capacity than the active edition provides.
        self.second_request = {**self.request, 'receipt': 'second-result', 'at': 111,
                               'discipline': 'para-sprint', 'entries': 15}
        self.second = self.invoke('decide', self.second_request)
        self.assertIsNone(self.second['selected'])
        # A third segment with an exposure that can receive feedback.
        self.third_request = {**self.request, 'receipt': 'third-result', 'at': 112,
                              'discipline': 'para-100m'}
        self.third = self.invoke('decide', self.third_request)
        self.feedback = {'receipt': self.request['receipt'], 'event': 'read-one',
                         'at': 113, 'received': 114, 'label': 'announcement_read'}
        self.invoke('feedback', self.feedback)
        self.cutoff = 130
        self.event = 'wheelchair-gala'

    def stage_candidates(self):
        wide = deepcopy(self.stage)
        wide['name'] = 'wide-candidate'
        wide['entries'][0]['caption_columns'] = 120
        wide['entries'][1]['caption_columns'] = 120
        wide_number = self.invoke('stage', wide)['edition']
        narrow = deepcopy(self.stage)
        narrow['name'] = 'narrow-candidate'
        narrow['entries'][0]['caption_columns'] = 24
        narrow['entries'][1]['caption_columns'] = 24
        narrow_number = self.invoke('stage', narrow)['edition']
        return wide_number, narrow_number

    def evaluate(self, **overrides):
        payload = {'event': self.event, 'scope': self.request['scope'],
                   'cutoff': self.cutoff, 'editions': [1, *self.stage_candidates()]}
        payload.update(overrides)
        return self.invoke('run-pre-event-shadow-evaluation', payload)

    def result_for(self, report, number):
        return next(row for row in report['results'] if row['edition'] == number)

    def test_evaluation_is_unique_and_replay_reads_the_original_record(self):
        first = self.evaluate()
        self.assertFalse(first['replayed'])
        self.assertEqual(first['editions'], [1, 2, 3])
        self.assertEqual(first['evidence_segments'],
                         ['para-100m', 'para-sprint', 'wheelchair-racing'])
        # Re-running the same event, even with a different cutoff, returns the stored record.
        replay = self.evaluate(cutoff=200)
        self.assertTrue(replay['replayed'])
        self.assertEqual(replay['cutoff'], self.cutoff)
        stored = self.invoke('read-pre-event-shadow-evaluation', {'event': self.event})
        self.assertEqual(stored['evaluation_key'], first['evaluation_key'])
        self.assertEqual(stored['results'], first['results'])

    def test_only_evidence_arrived_by_the_cutoff_is_used(self):
        report = self.evaluate()
        # A frame arriving after the cutoff does not change the stored evaluation.
        late = {**self.frames[1], 'sequence': 3, 'at': 128,
                'received': self.cutoff + 5,
                'schema': 2, 'payload': {**self.frames[1]['payload'], 'playable': False}}
        self.invoke('observe', late)
        replay = self.evaluate()
        self.assertTrue(replay['replayed'])
        self.assertEqual(replay['results'], report['results'])
        # The next event's evaluation at the same cutoff surfaces it as deferred evidence.
        next_event = self.evaluate(event='wheelchair-gala-rerun', cutoff=self.cutoff)
        deferred = next_event['deferred_evidence']['frames']
        self.assertEqual([row['sequence'] for row in deferred], [3])
        self.assertEqual(next_event['deferred_evidence']['feedback'], [])

    def test_late_feedback_correction_is_deferred_to_the_next_evaluation(self):
        before = self.evaluate()
        correction = {'receipt': self.third_request['receipt'], 'event': 'late-one',
                      'at': 114, 'received': self.cutoff + 2, 'label': 'announcement_delayed'}
        self.invoke('feedback', correction)
        replay = self.evaluate()
        self.assertTrue(replay['replayed'])
        self.assertEqual(replay['results'], before['results'])
        # At the original cutoff a fresh event still sees the correction as deferred.
        waiting = self.evaluate(event='gala-waiting', cutoff=self.cutoff)
        self.assertEqual([row['event'] for row in waiting['deferred_evidence']['feedback']],
                         ['late-one'])
        # A later evaluation adopts the correction: it is no longer deferred and
        # now counts toward the feedback-based score.
        follow_up = self.evaluate(event='gala-with-corrections', cutoff=self.cutoff + 3)
        self.assertEqual(follow_up['deferred_evidence']['feedback'], [])
        # Every candidate shares the track-board key that the delayed receipt exposed.
        active = self.result_for(follow_up, 1)
        self.assertGreaterEqual(active['feedback']['announcement_delayed'], 1)

    def test_recommendation_names_winner_and_segments_lost_by_rejected_versions(self):
        report = self.evaluate()
        # The wide candidate covers the capacity-constrained segment the active one cannot.
        self.assertEqual(report['recommendation']['edition'], 2)
        wide, active, narrow = (self.result_for(report, number) for number in (2, 1, 3))
        self.assertEqual(wide['lost_segments'], [])
        self.assertEqual(wide['risk'], 'none')
        self.assertEqual(active['playable_segments'], ['para-100m', 'wheelchair-racing'])
        # The narrow candidate removes pictures the active edition currently provides.
        self.assertEqual(narrow['lost_segments'], ['para-100m', 'wheelchair-racing'])
        self.assertEqual(narrow['risk'], 'hold_candidate')
        self.assertEqual(narrow['risk_segments'], ['para-100m', 'wheelchair-racing'])

    def test_held_candidate_is_excluded_from_recommendation(self):
        report = self.evaluate(risk_threshold_pct=10)
        self.assertEqual(report['recommendation']['edition'], 2)
        held = {row['edition'] for row in report['results'] if row['risk'] == 'hold_candidate'}
        self.assertEqual(held, {3})

    def test_system_can_let_the_segment_bear_the_risk(self):
        # Two of the two segments the active edition covers are lost (100%).
        report = self.evaluate(risk_threshold_pct=100)
        narrow = self.result_for(report, 3)
        self.assertEqual(narrow['risk'], 'risk_borne_by_segment')
        defaulted = self.evaluate(event='default-threshold')
        self.assertEqual(self.result_for(defaulted, 3)['risk'], 'hold_candidate')
        accepted = self.evaluate(event='explicit-accept', accept_risk=True)
        self.assertEqual(self.result_for(accepted, 3)['risk'], 'risk_borne_by_segment')
        # The active edition is never held; it remains the safe fallback.
        self.assertEqual(self.result_for(accepted, 1)['risk'], 'none')

    def test_feedback_arrived_by_cutoff_improves_the_score(self):
        report = self.evaluate()
        active = self.result_for(report, 1)
        self.assertEqual(active['feedback']['announcement_read'], 1)
        self.assertGreater(active['read_rate'], 0.5)

    def test_evaluation_requires_the_active_edition(self):
        with self.assertRaises(ServiceError) as raised:
            self.invoke('run-pre-event-shadow-evaluation',
                        {'event': self.event, 'scope': self.request['scope'],
                         'cutoff': self.cutoff, 'editions': [2, 3]})
        self.assertEqual(raised.exception.status, 422)

    def test_unknown_candidate_edition_is_rejected_as_invalid_input(self):
        with self.assertRaises(ServiceError) as raised:
            self.invoke('run-pre-event-shadow-evaluation',
                        {'event': 'ghost', 'scope': self.request['scope'],
                         'cutoff': self.cutoff, 'editions': [1, 99]})
        self.assertEqual(raised.exception.status, 422)

    def test_evaluation_requires_stored_evidence(self):
        self.stage_candidates()
        with self.assertRaises(ServiceError) as raised:
            self.invoke('run-pre-event-shadow-evaluation',
                        {'event': 'empty-venue', 'scope': 'unused-scope',
                         'cutoff': self.cutoff, 'editions': [1, 2]})
        self.assertEqual(raised.exception.code, 'no_evidence')

    def test_unknown_evaluation_is_a_structured_miss(self):
        with self.assertRaises(ServiceError) as raised:
            self.invoke('read-pre-event-shadow-evaluation', {'event': 'never-run'})
        self.assertEqual(raised.exception.status, 404)

    def test_edition_set_must_have_two_or_three_unique_members(self):
        base = {'event': 'bad-set', 'scope': self.request['scope'], 'cutoff': self.cutoff}
        for editions_value in ([1], [1, 1], [1, 2, 3, 4]):
            with self.assertRaises(ServiceError) as raised:
                self.invoke('run-pre-event-shadow-evaluation',
                            {**base, 'editions': editions_value})
            self.assertEqual(raised.exception.status, 422)
