"""Generated recording notices are not conversation evidence."""
import unittest
from dataclasses import replace
from unittest.mock import Mock
from escuchito_core import review, summary_loop
from escuchito_core.pipeline.transcript_render import Withheld, render_body, build_frontmatter


def notice_document():
    return build_frontmatter('2026-09-22T12:00:00+00:00', 0, None, 'turbo', 'Garden meeting', [], 0, quarantined=1) + render_body([], [Withheld(0, 'omi', 'gated', 239, 'only four distinct 4-grams', True)])


class NoticeAnalysisTests(unittest.TestCase):
    def test_publisher_notice_only_has_no_conversation(self):
        self.assertEqual(review.conversation_text(notice_document()).strip(), '')

    def test_notice_never_reaches_local_model(self):
        invoke = Mock(return_value={'title':'Quarantine','summary':'Audio in quarantine.','topics':[], 'participants':[]})
        with self.assertRaisesRegex(ValueError, 'No conversation'):
            review.analyze(notice_document(), invoke=invoke)
        invoke.assert_not_called()

    def test_mixed_recording_keeps_speech_but_not_notices(self):
        speech = '[00:00 - 00:05] Maya: Please review the quarantine procedure.'
        body = review.conversation_text(notice_document()+'\n'+speech)
        self.assertIn(speech, body)
        self.assertNotIn('4-grams', body)
        self.assertNotIn('Garden meeting', body)

    def test_real_renderer_truncation_notice_is_not_speech(self):
        from escuchito_core.pipeline.transcript_render import Seg
        reasons = ['truncated pull recovered by operator: 5 seconds recovered',
                   'truncated pull recovered by operator',
                   'truncated pull recovered by operator; codec not recorded at pull time, assumed opus-fs320']
        for reason in reasons:
            for status in ['transcribed', 'failed']:
                with self.subTest(reason=reason, status=status):
                    seg = Seg(0, 'omi', status, '2026-09-22T12:00:00Z', None, 5,
                              asr=[(0, 5, 'Maya: We need an estimate.')], incomplete_reason=reason)
                    text = render_body([seg])
                    self.assertTrue(review.has_recording_notices(text))
                    body = review.conversation_text(text)
                    self.assertNotIn('truncated pull', body)
                    self.assertNotIn('TRANSCRIPTION FAILED', body)
                    if status == 'transcribed':
                        self.assertIn('Maya: We need an estimate.', body)
                    else:
                        self.assertFalse(body.strip())

    def test_plain_speech_and_bracketed_spoken_words_survive(self):
        for text in ('Maya: We quarantined the parcel.', '[00:00 - 00:05] [QUARANTINED] is the label.', 'We discussed [DISCARDED] labels.'):
            self.assertEqual(review.conversation_text(text), text)


class ExistingNoticeTests(unittest.TestCase):
    def setUp(self):
        from tests.test_review import ReviewLibraryTests
        self.fixture = ReviewLibraryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.ident = self.fixture.session()
        self.conn = self.fixture.conn
        self.path = review.transcript_path(self.conn, self.fixture.paths, self.ident)
        self.path.write_text(notice_document())
        review.update(self.conn, self.ident, {"title":"False title", "summary":"False summary",
            "participants":[{"name":"QUARANTINED"}], "topics":["Quarantine"],
            "analysis_status":"ready", "jev_status":"ready", "jev":{"categories":[]},
            "sent_path":"preserved", "reviewed":True, "categories_edited":True, "categories":[]})

    def test_existing_suggestions_cleared_without_changing_source_or_user_state(self):
        before = self.path.read_bytes()
        data = review.refresh_analysis_input(self.conn, self.ident, self.path.read_text())
        self.assertEqual(data['analysis_status'], 'no_conversation')
        self.assertEqual(data['participants'], [])
        self.assertEqual(data['summary'], '')
        self.assertEqual(data['jev'], {"categories":[]})  # a removed feature's field: left, ignored (MIG-2)
        self.assertEqual(data['sent_path'], 'preserved')
        self.assertTrue(data['reviewed'])
        self.assertTrue(data['categories_edited'])
        self.assertEqual(self.path.read_bytes(), before)

    def test_manual_edits_survive_cleanup(self):
        review.update(self.conn, self.ident, {'edited':True, 'summary':'My own note', 'participants':[{'name':'Maya','confirmed':True}]})
        data = review.refresh_analysis_input(self.conn, self.ident, self.path.read_text())
        self.assertEqual(data['summary'], 'My own note')
        self.assertEqual(data['participants'][0]['name'], 'Maya')

    def test_mixed_recording_requeues_draft_once(self):
        text = self.path.read_text() + '\n[00:00 - 00:05] Maya: We need an estimate.'
        data = review.refresh_analysis_input(self.conn, self.ident, text)
        self.assertEqual(data['analysis_status'], 'pending')
        review.update(self.conn, self.ident, {'analysis_status':'ready', 'summary':'Actual speech'})
        data = review.refresh_analysis_input(self.conn, self.ident, text)
        self.assertEqual(data['summary'], 'Actual speech')

    def test_background_analysis_repairs_cached_notice_without_model(self):
        from unittest.mock import patch
        app = self.fixture.app
        app.settings = replace(app.settings, consent_accepted=True)
        with patch.object(app._stop, 'wait', side_effect=[False, True]), patch.object(review, 'analyze') as analyze:
            summary_loop.run(app.ctx)
        analyze.assert_not_called()
        self.assertEqual(review.metadata(self.conn, self.ident)['analysis_status'], 'no_conversation')
