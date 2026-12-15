import unittest
from reader_service import source_notice, courtesy_only, reader_link, SITE, GUIDES
from image_handler import NewsImage, image_rank

class ReaderServiceTests(unittest.TestCase):
    def test_unavailable(self):
        for msg in ('This content isn’t available right now', "This content isn't available",
                    '<p>Log into Facebook to see this</p>', 'Mobile uploads', 'Timeline Photos',
                    'Sorry, this page isn&#8217;t available', ' ', 'Photos from City Hall’s post'):
            self.assertTrue(source_notice('City Hall',msg), msg)
        self.assertFalse(source_notice('Mobile uploads', 'A road closure begins Monday on Main Street.'))
        self.assertFalse(source_notice('Water service unavailable', 'Check your county boil-water notice.'))
    def test_thanks(self):
        self.assertTrue(courtesy_only('Town thanks local donor', 'Community spirit on display.'))
        self.assertFalse(courtesy_only('Town thanks local donor', 'Register before Jan. 1.'))
    def test_selected_link(self):
        link = reader_link(SITE,'School closings announced','<p>Detours are in effect.</p>')
        self.assertIn('/mississippi-school-closings/',link)
        self.assertEqual(link.count('href='),1)
        self.assertFalse(reader_link(SITE,'School closings',link))
        self.assertFalse(reader_link('https://example.com','Job fair',''))
        self.assertFalse(reader_link(SITE,'Basketball results',''))
        for pattern,path,label in GUIDES:
            self.assertNotIn('..',path)
            self.assertNotIn('://',path)
    def test_image(self):
        def rank(w,h):
            return image_rank(NewsImage('path','credit','source',w,h))
        self.assertGreater(rank(1200,675),rank(1300,1700))
        self.assertGreater(rank(1600,900),rank(1199,670))
