"""Regression cases for thin-source rejection and the five-W publication contract."""
import json
import unittest
import requests
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from unittest.mock import Mock, patch
from ai_rewriter import (InsufficientSource, ModelOutputError, Verification,
                         rewrite_article, validate_publication_article, word_count)
from feed_parser import fetch_feeds_with_raw, check_reported_score
from main import run_feed_processing
from wordpress_api import WordPressAPI
import test_workflow
from test_workflow import SOURCE, packet, draft, fake_client


class ConfirmedScoreTest(unittest.TestCase):
    def test_conflicting_recap_can_run_after_the_scores_are_corrected(self):
        url = "https://hailstate.com/news/2026/11/27/mens-basketball-msu-falls-to-penn-state-in-battle-4-atlantis-finale"
        entry = Mock(link=url, content="Penn State won 66-61.")
        with self.assertRaises(InsufficientSource):
            check_reported_score(entry)
        entry.content = "Penn State won 68–63 after a 37–25 second half."
        with self.assertRaises(InsufficientSource):
            check_reported_score(entry)
        entry.content = "Penn State won 68–63 after a 39–27 second half."
        check_reported_score(entry)
        check_reported_score(Mock(link=url+"-another-game", content="Penn State won 66-61."))


class EditorialQualityTests(unittest.TestCase):
    def test_missing_who_or_what_stops_before_writer(self):
        for question in ('who', 'what'):
            extraction = packet()
            setattr(extraction.five_ws, question, [])
            client = fake_client(extraction=extraction)
            with self.subTest(question=question), self.assertRaisesRegex(InsufficientSource, question):
                rewrite_article('Story', SOURCE, 'https://example.org', client)
            self.assertEqual(client.responses.parse.call_count, 1)

    def test_unsupplied_where_when_or_why_does_not_block_a_supported_article(self):
        from ai_rewriter import validate_publication_article
        for question in ('where', 'when', 'why'):
            extraction = packet()
            setattr(extraction.five_ws, question, [])
            client = fake_client(extraction=extraction)
            with self.subTest(question=question):
                validate_publication_article(rewrite_article('Story', SOURCE, 'https://example.org', client))
                self.assertEqual(client.responses.parse.call_count, 3)

    def test_approved_agency_notice_does_not_need_a_named_who_in_its_own_text(self):
        from ai_rewriter import validate_publication_article
        extraction = packet()
        extraction.five_ws.who = []
        with self.assertRaisesRegex(InsufficientSource, 'who'):
            rewrite_article('Notice', SOURCE, 'https://example.org', fake_client(extraction=extraction))
        extraction = packet()
        extraction.five_ws.who = []
        client = fake_client(extraction=extraction)
        article = rewrite_article('Notice', SOURCE, 'https://example.org', client,
            publisher='Mississippi Department of Transportation on Facebook', approved_primary_source=True)
        self.assertTrue(article.evidence['publisher_supplies_who'])
        self.assertIn('Name that publisher', client.responses.parse.call_args_list[1].kwargs['input'][0]['content'])
        validate_publication_article(article)
        # The record alone cannot waive the check for an unapproved source.
        article.evidence['publisher_supplies_who'] = False
        with self.assertRaisesRegex(InsufficientSource, 'who'):
            validate_publication_article(article)

    def test_long_excerpt_is_cut_to_whole_sentences_before_verification(self):
        from ai_rewriter import shorten_excerpt
        first = 'Tupelo Library plans a public book sale on September 12 at 10 a.m. in Tupelo.'
        text = first + ' ' + 'Proceeds support the community reading program and the replacement of worn materials in the collection.'
        self.assertGreater(len(text), 160)
        self.assertEqual(shorten_excerpt(text), first)
        self.assertEqual(shorten_excerpt(first), first)
        cut = shorten_excerpt('word ' * 60)
        self.assertLessEqual(len(cut), 160)
        self.assertTrue(cut.endswith('word\u2026'))

    def test_each_side_of_a_joined_score_or_round_list_is_supported(self):
        from ai_rewriter import numeric_tokens, supported_numbers
        source = 'She shot 73-75-76 and State won 114-19 on 10/26.'
        self.assertFalse(numeric_tokens('Rounds of 73, 75 and 76; State scored 114.') - supported_numbers(source))
        self.assertFalse(numeric_tokens('State won 114-19.') - supported_numbers(source))
        # A reversed score, an invented number and a changed month/day still fail.
        self.assertEqual(numeric_tokens('State won 19-114.') - supported_numbers(source), {'19-114'})
        self.assertEqual(numeric_tokens('She shot 74.') - supported_numbers(source), {'74'})
        self.assertTrue(numeric_tokens('on Oct. 25') - supported_numbers(source))
        self.assertTrue(numeric_tokens('scored 26 points') - supported_numbers(source))

    def test_day_range_shares_its_month(self):
        from ai_rewriter import numeric_tokens
        source = numeric_tokens('closed from 7 p.m. on Friday, Nov. 13 until 4 a.m. on Monday, Nov. 16')
        for draft in ('closed Nov. 13-16', 'closed Nov. 13 through 16', 'closed November 13 to 16',
                      'from 7 p.m. Nov. 13 to 4 a.m. Nov. 16'):
            with self.subTest(draft=draft):
                self.assertFalse(numeric_tokens(draft) - source)
        self.assertEqual(numeric_tokens('Nov. 13-15, 2026'), numeric_tokens('November 13 and 15, 2026'))
        # A changed end date or month still fails, and a clock time is not a day.
        self.assertTrue(numeric_tokens('closed Nov. 13-17') - source)
        self.assertTrue(numeric_tokens('closed Dec. 13-16') - source)
        self.assertEqual(numeric_tokens('Nov. 13 to 4 a.m.'), {'11/13', '4'})
        self.assertEqual(numeric_tokens('Nov. 13 to 4:30 p.m.'), {'11/13', '4:30'})

    def test_fact_and_length_floors_match_what_a_short_source_can_support(self):
        import ai_rewriter
        self.assertEqual((ai_rewriter.MIN_FACTS, ai_rewriter.MIN_ARTICLE_WORDS, ai_rewriter.MIN_PARAGRAPHS), (5, 100, 3))
        # A body floor above the source floor can only be met by padding.
        self.assertLess(ai_rewriter.MIN_ARTICLE_WORDS, ai_rewriter.MIN_SOURCE_WORDS)
        self.assertLessEqual(ai_rewriter.MIN_BRIEF_WORDS, ai_rewriter.MIN_BRIEF_SOURCE_WORDS)

    def test_approval_cannot_bypass_quality(self):
        extraction = packet()
        extraction.substantive = False
        client = fake_client(extraction=extraction)
        with self.assertRaisesRegex(InsufficientSource, 'reader value'):
            rewrite_article('Story', SOURCE, 'https://example.org', client, approved_primary_source=True)
        self.assertEqual(client.responses.parse.call_count, 1)

    def test_repeated_fact_with_new_ids_does_not_qualify(self):
        extraction = packet()
        for fact in extraction.facts:
            fact.evidence = extraction.facts[0].evidence
        with self.assertRaisesRegex(InsufficientSource, 'distinct supported facts'):
            rewrite_article('Story', SOURCE, 'https://example.org', fake_client(extraction=extraction))

    def test_source_link_headline_excerpt_cannot_satisfy_body_length(self):
        generated = draft()
        generated.paragraphs = generated.paragraphs[:1]
        client = fake_client(generated=generated)
        with self.assertRaisesRegex(InsufficientSource, 'body words'):
            rewrite_article('Story', SOURCE, 'https://example.org', client)
        self.assertEqual(client.responses.parse.call_count, 2)

    def test_padding_rejected_even_above_minimum(self):
        generated = draft()
        generated.paragraphs[2].text = generated.paragraphs[1].text
        with self.assertRaisesRegex(ModelOutputError, 'padding'):
            rewrite_article('Story', SOURCE, 'https://example.org', fake_client(generated=generated))

    def test_quality_verifier_can_reject_factually_supported_prose(self):
        verification = Verification(supported=True, issues=['Generic filler; why is missing'], quality_passed=False)
        with self.assertRaisesRegex(ModelOutputError, 'Factual verification failed'):
            rewrite_article('Story', SOURCE, 'https://example.org', fake_client(verification=verification))

    def test_false_quality_boolean_without_issues_still_rejects(self):
        verification = Verification(supported=True, issues=[], quality_passed=False)
        with self.assertRaises(ModelOutputError):
            rewrite_article('Story', SOURCE, 'https://example.org', fake_client(verification=verification))

    def test_good_article_passes_final_boundary_and_records_counts(self):
        result = rewrite_article('Story', SOURCE, 'https://example.org', fake_client())
        validate_publication_article(result)
        self.assertGreaterEqual(result.evidence['body_words'], 300)
        self.assertEqual(result.evidence['source_words'], word_count(SOURCE))
        with self.assertRaisesRegex(ModelOutputError, 'differs'):
            validate_publication_article(replace(result, body=result.body + '<p>Unverified addition.</p>'))

    def test_missing_body_w_reference_is_rejected(self):
        generated = draft()
        generated.paragraphs[0].fact_ids = ['f1', 'f2', 'f7']
        with self.assertRaisesRegex(ModelOutputError, 'when'):
            rewrite_article('Story', SOURCE, 'https://example.org', fake_client(generated=generated))

    def test_stale_publication_not_revived_by_updated_timestamp(self):
        now = datetime.now(timezone.utc)
        xml = ('<feed xmlns="http://www.w3.org/2005/Atom"><title>Test</title><entry>'
               '<title>Old story</title><id>old</id><link href="https://example.org/old"/>'
               f'<published>{(now-timedelta(days=90)).isoformat()}</published>'
               f'<updated>{now.isoformat()}</updated></entry></feed>').encode()
        with patch('feed_parser.fetch_bytes', return_value=(xml,'application/atom+xml','https://example.org/feed')):
            self.assertEqual(fetch_feeds_with_raw(['https://example.org/feed']), [])


class PublicationBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_workflow.PublishingTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_thin_sources_do_not_starve_a_later_complete_story(self):
        f = self.fixture
        f.cfg.max_posts_per_run = 1
        thin = [replace(f.entry, link=f'https://example.org/brief-{i}', content='Thank you for coming.') for i in range(20)]
        with patch('main.fetch_feeds_with_raw', return_value=[(e,{}) for e in thin+[f.entry]]), \
             patch('main.get_source_image', return_value=test_workflow.NewsImage('test.jpg','Credit','https://example.org/image.jpg')) as image, \
             patch('main.rewrite_article', return_value=f.article) as rewrite:
            stats = run_feed_processing(f.cfg, client=Mock(), wp=f.wp)
        self.assertEqual(stats['skipped'], 20)
        self.assertEqual(stats['created'], 1)
        rewrite.assert_called_once()
        image.assert_called_once()

    def test_duplicate_headline_never_uploads_or_publishes(self):
        f = self.fixture
        f.wp.find_duplicate_headline.return_value = 42
        stats = f.run_flow()
        self.assertEqual(stats['duplicates'], 1)
        f.wp.taxonomy.assert_not_called()
        f.wp.upload_media.assert_not_called()
        f.wp.upsert.assert_not_called()

    def test_bad_evidence_from_other_caller_never_publishes(self):
        f = self.fixture
        f.article.evidence = {}
        stats = f.run_flow()
        self.assertEqual(stats['held'], 1)
        f.wp.upsert.assert_not_called()

    def test_duplicate_lookup_error_fails_closed(self):
        f = self.fixture
        f.wp.find_duplicate_headline.side_effect = TimeoutError()
        stats = f.run_flow()
        self.assertEqual(stats['errors'], 1)
        f.wp.upsert.assert_not_called()


class DuplicateLookupTests(unittest.TestCase):
    def test_exact_page_boundary_continues_to_next_status(self):
        wp = WordPressAPI('https://example.org', 'test', 'test')
        wp.supported_statuses = ['publish', 'private']
        response = requests.Response()
        response.status_code = 400
        response._content = b'{"code":"rest_post_invalid_page_number"}'
        error = requests.HTTPError(response=response)
        wp.request = Mock(side_effect=[
            [{'id': i, 'title': {'rendered': 'Other story'}} for i in range(100)],
            error, [{'id': 201, 'title': {'rendered': 'Exact match'}}]])
        self.assertEqual(wp.find_duplicate_headline('Exact match'), 201)
        self.assertEqual(wp.request.call_args.kwargs['params']['status'], 'private')
        wp.request = Mock(side_effect=error)
        with self.assertRaises(requests.HTTPError):
            list(wp.posts())

    def test_exact_normalized_title_and_pagination(self):
        wp = WordPressAPI('https://example.org','test','test')
        wp.supported_statuses = ['publish']
        wp.request = Mock(side_effect=[
            [{'id':i,'title':{'rendered':'Other story'}} for i in range(100)],
            [{'id':123,'title':{'rendered':'School &amp; library: expansion'}}]])
        self.assertEqual(wp.find_duplicate_headline('School & library expansion'), 123)
        self.assertEqual(wp.request.call_args.kwargs['params']['page'], 2)

    def test_similar_title_is_not_blocked(self):
        wp = WordPressAPI('https://example.org','test','test')
        wp.supported_statuses = ['publish']
        wp.request = Mock(return_value=[{'id':123,'title':{'rendered':'Library expansion approved'}}])
        self.assertIsNone(wp.find_duplicate_headline('Library expansion delayed'))
