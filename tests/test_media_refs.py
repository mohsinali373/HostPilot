"""Unused-media pruning (WP Migration & Cleanup, WP Rebuild & Clean, the remote cleaner) must never move an
image the site still uses. Each case here is a way a used image used to be taken for unused.
Run: venv/Scripts/python.exe -m unittest test_media_refs
"""
import os
import tempfile
import unittest
from unittest.mock import patch

import wp_clean_engine as ce
import wp_media_scan as scan

ARABIC = "صورة.jpg"          # an image named in Arabic script


class ReferenceExtraction(unittest.TestCase):
    def refs(self, text):
        return ce.media_refs(text)

    def test_names_in_a_comma_or_space_separated_list(self):
        self.assertTrue({"a.jpg", "b.jpg", "c.png"} <= self.refs("a.jpg,b.jpg c.png"))

    def test_name_right_after_a_quote_or_bracket(self):
        self.assertTrue({"first.jpg", "second.jpg"} <= self.refs("('first.jpg',[second.jpg]"))

    def test_json_escaped_url(self):
        self.assertIn("hero.jpg", self.refs(r'"url":"https:\/\/s.com\/wp-content\/uploads\/2023\/05\/hero.jpg"'))

    def test_url_encoded_and_unicode_escaped_names(self):
        self.assertIn(ARABIC, self.refs("uploads/2023/05/%D8%B5%D9%88%D8%B1%D8%A9.jpg"))
        self.assertIn(ARABIC, self.refs(r"uploads\/2023\/05\/صورة.jpg"))

    def test_utf8_name_read_byte_for_byte_from_the_dump(self):
        raw = ("uploads/2023/05/" + ARABIC).encode("utf-8").decode("latin-1")     # how iter_statements reads it
        self.assertIn(ARABIC, self.refs(raw))

    def test_name_with_spaces_still_counts(self):
        self.assertIn("my photo.jpg", self.refs("uploads/2023/05/my photo.jpg"))


class UsedMatching(unittest.TestCase):
    def used(self, name, *referenced):
        return ce.MediaRefs(set(referenced)).used(name)

    def test_sizes_and_wordpress_edits_of_a_used_image(self):
        for name in ("photo.jpg", "photo-300x200.jpg", "photo-scaled.jpg", "photo-rotated.jpg",
                     "photo-e1612345678901.jpg", "photo-e1612345678901-300x200.jpg", "photo-1024x683@2x.jpg"):
            self.assertTrue(self.used(name, "photo-scaled.jpg"), name)

    def test_webp_and_avif_copies_of_a_used_image(self):
        for name in ("photo.webp", "photo.jpg.webp", "photo.avif", "photo-300x200.webp"):
            self.assertTrue(self.used(name, "photo.jpg"), name)

    def test_an_unrelated_image_is_still_unused(self):
        self.assertFalse(self.used("other.jpg", "photo.jpg"))
        self.assertFalse(self.used("photo-2.jpg", "photo.jpg"))


class UploadEntries(unittest.TestCase):
    def test_top_level_uploads_entries_named_in_the_database(self):
        text = (r'"https:\/\/s.com\/wp-content\/uploads\/revslider\/home\/a.jpg" '
                "<img src='/wp-content/uploads/logo.png'> uploads/2023/05/x.jpg")
        self.assertEqual(ce.upload_entries(text), {"revslider", "logo.png", "2023"})


def write(path, text, encoding="utf-8"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding=encoding) as f:
        f.write(text)


class MediaStep(unittest.TestCase):
    """wp_media_scan --mode media over an extracted wp-content."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.content = os.path.join(self.tmp.name, "wp-content")
        self.month = os.path.join(self.content, "uploads", "2023", "05")
        for name in ("used.jpg", "used-300x200.jpg", "used.webp", "listed.jpg", "themebg.jpg", "cssbg.png",
                     ARABIC, "dead.jpg"):
            write(os.path.join(self.month, name), "x")
        write(os.path.join(self.content, "themes", "mytheme", "style.css"),
              "body{background:url(../../uploads/2023/05/themebg.jpg)}")
        write(os.path.join(self.content, "uploads", "elementor", "css", "post-1.css"),
              ".x{background-image:url(https://s.com/wp-content/uploads/2023/05/cssbg.png)}")
        self.sql = os.path.join(self.tmp.name, "site.sql")
        dump = ("CREATE TABLE `wp_posts` (`ID` int, `post_content` longtext);\n"
                "INSERT INTO `wp_posts` VALUES (1,'<img src=\\\"https://s.com/wp-content/uploads/2023/05/used.jpg\\\">'),"
                "(2,'gallery: x.jpg,listed.jpg'),(3,'uploads/2023/05/" + ARABIC + "');\n")
        with open(self.sql, "wb") as f:
            f.write(dump.encode("utf-8"))
        self.out = os.path.join(self.tmp.name, "removed")

    def test_only_the_really_dead_image_moves_out(self):
        with patch.object(scan, "report_out") as report, patch.object(scan, "log"):
            scan.run_media(self.content, self.sql, self.out)
        left = sorted(os.listdir(self.month))
        self.assertEqual(left, sorted(["used.jpg", "used-300x200.jpg", "used.webp", "listed.jpg", "themebg.jpg",
                                       "cssbg.png", ARABIC]))
        self.assertTrue(os.path.isfile(os.path.join(self.out, "2023", "05", "dead.jpg")))
        self.assertEqual(report.call_args[0][0]["moved"], 1)

    def test_upload_entries_mode_lists_what_the_database_names(self):
        write(self.sql, "INSERT INTO `wp_options` VALUES (1,'slider','https://s.com/wp-content/uploads/revslider/a.jpg');\n")
        with patch.object(scan, "report_out") as report, patch.object(scan, "log"):
            scan.run_upload_entries(self.content, self.sql)
        self.assertIn("revslider", report.call_args[0][0]["entries"])


class CleanUploadsKeepsReferencedFolders(unittest.TestCase):
    def test_plugin_folder_the_database_uses_stays(self):
        with tempfile.TemporaryDirectory() as tmp:
            uploads = os.path.join(tmp, "uploads")
            write(os.path.join(uploads, "revslider", "a.jpg"), "x")
            write(os.path.join(uploads, "wpforms", "b.txt"), "x")
            rep = ce.CleanReport()
            ce.clean_uploads(uploads, rep, used_media={"a.jpg"}, used_entries={"revslider"}, remove_empty=False)
            self.assertTrue(os.path.isdir(os.path.join(uploads, "revslider")))
            self.assertFalse(os.path.isdir(os.path.join(uploads, "wpforms")))


if __name__ == "__main__":
    unittest.main()
