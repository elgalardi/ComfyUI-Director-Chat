"""Keep this chat's images: copy out of the startup-cleared folder, delete with the chat, travel in the export.
Needs ComfyUI on the path (comfy_api); skipped otherwise."""
import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
try:
    _argv, sys.argv = sys.argv[:], ["test", "--cpu"]
    try:
        import comfy.options
        comfy.options.enable_args_parsing()
        import comfy.cli_args  # noqa: F401
    finally:
        sys.argv = _argv
    import comfy_api.latest  # noqa: F401
    sys.path.insert(0, str(ROOT.parent))
    chat = importlib.import_module(ROOT.name + ".prompt_chat")
    REASON = ""
except Exception as error:  # noqa: BLE001
    chat = None
    REASON = f"ComfyUI not importable: {error}"


@unittest.skipIf(chat is None, REASON)
class KeptImagesTests(unittest.TestCase):
    def setUp(self):
        from PIL import Image
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        attach = os.path.join(self.root, chat.ATTACH_FOLDER)
        os.makedirs(attach)
        Image.new("RGB", (3000, 1500), (200, 30, 30)).save(os.path.join(attach, "shot.png"))
        Image.new("RGB", (400, 300), (30, 200, 30)).save(os.path.join(attach, "frame_01.jpg"))

    def tearDown(self):
        self.tmp.cleanup()

    def kept_dir(self, chat_id):
        return os.path.join(self.root, chat.KEPT_FOLDER, chat_id)

    def test_keep_copies_as_small_jpeg_and_survives_the_startup_clear(self):
        from PIL import Image
        kept = chat.keep_images("abc123", ["shot.png", "frame_01.jpg", "gone.png"], self.root)
        self.assertEqual(set(kept), {"shot.png", "frame_01.jpg"})  # a file already gone is left out
        self.assertEqual(kept["shot.png"], {"name": "shot.jpg", "subfolder": "director_chat_kept/abc123"})
        with Image.open(os.path.join(self.kept_dir("abc123"), "shot.jpg")) as picture:
            self.assertEqual(max(picture.size), chat.KEPT_SIDE)
            self.assertEqual(picture.format, "JPEG")
        chat.clear_attachments(os.path.join(self.root, chat.ATTACH_FOLDER))  # what every ComfyUI start does
        self.assertFalse(os.listdir(os.path.join(self.root, chat.ATTACH_FOLDER)))
        self.assertTrue(os.path.isfile(os.path.join(self.kept_dir("abc123"), "shot.jpg")))

    def test_keeping_twice_does_not_rewrite(self):
        chat.keep_images("abc123", ["shot.png"], self.root)
        path = os.path.join(self.kept_dir("abc123"), "shot.jpg")
        stamp = os.path.getmtime(path)
        os.utime(path, (stamp - 100, stamp - 100))
        chat.keep_images("abc123", ["shot.png"], self.root)
        self.assertEqual(os.path.getmtime(path), stamp - 100)

    def test_chat_ids_and_names_cannot_leave_the_folder(self):
        for bad in ("", "../x", "a/b", "x" * 41, "..", "a b"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                chat.keep_images(bad, ["shot.png"], self.root)
        kept = chat.keep_images("abc123", ["../../etc/passwd", "../" + chat.ATTACH_FOLDER + "/shot.png"], self.root)
        self.assertEqual(list(kept), ["shot.png"])  # only the base name counts
        self.assertEqual(chat.drop_kept(["../..", "x/y"], self.root), 0)
        self.assertTrue(os.path.isdir(self.root))

    def test_clean_attachments_accepts_only_the_two_folders(self):
        items = [{"name": "a.png", "subfolder": "director_chat"},
                 {"name": "b.jpg", "subfolder": "director_chat_kept/abc123"},
                 {"name": "c.jpg", "subfolder": "director_chat_kept/../secret"},
                 {"name": "d.jpg", "subfolder": "elsewhere"},
                 {"name": "e.jpg"}]
        self.assertEqual([i["subfolder"] for i in chat.clean_attachments(items)],
                         ["director_chat", "director_chat_kept/abc123", "director_chat", "director_chat", "director_chat"])

    def test_the_llm_still_sees_kept_images(self):
        kept = chat.keep_images("abc123", ["shot.png"], self.root)["shot.png"]
        import folder_paths
        with mock.patch.object(folder_paths, "get_input_directory", return_value=self.root):
            os.remove(os.path.join(self.root, chat.ATTACH_FOLDER, "shot.png"))  # after a restart
            self.assertTrue(chat.attachment_url(kept["name"], kept["subfolder"]).startswith("data:image/jpeg;base64,"))
            self.assertIsNone(chat.attachment_url("shot.png"))  # the original went with the restart

    def test_drop_deletes_only_that_chat(self):
        chat.keep_images("one", ["shot.png"], self.root)
        chat.keep_images("two", ["shot.png"], self.root)
        self.assertEqual(chat.drop_kept(["one", "missing"], self.root), 1)
        self.assertFalse(os.path.isdir(self.kept_dir("one")))
        self.assertTrue(os.path.isdir(self.kept_dir("two")))

    def test_export_and_import_carry_the_images(self):
        item = chat.keep_images("abc123", ["shot.png"], self.root)["shot.png"]
        data = chat.kept_data([item, {"name": "x.png", "subfolder": "director_chat"}], self.root)
        self.assertEqual(list(data), ["director_chat_kept/abc123/shot.jpg"])  # temporary images do not travel
        other = tempfile.TemporaryDirectory()  # another computer
        try:
            restored = chat.restore_kept("abc123", data, other.name)
            new = restored["director_chat_kept/abc123/shot.jpg"]
            self.assertEqual(new, {"name": "shot.jpg", "subfolder": "director_chat_kept/abc123"})
            with open(os.path.join(other.name, chat.KEPT_FOLDER, "abc123", "shot.jpg"), "rb") as a, \
                    open(os.path.join(self.kept_dir("abc123"), "shot.jpg"), "rb") as b:
                self.assertEqual(a.read(), b.read())
            bad = {"../evil.jpg": "data:image/jpeg;base64,AAAA", "x.exe": "data:image/jpeg;base64,AAAA",
                   "y.jpg": "not a data url"}
            self.assertEqual(set(chat.restore_kept("abc123", bad, other.name)), {"../evil.jpg"})
            self.assertFalse(os.path.exists(os.path.join(other.name, chat.KEPT_FOLDER, "evil.jpg")))
        finally:
            other.cleanup()

    def test_the_kept_folder_is_hidden_from_the_picture_browser(self):
        self.assertIn(chat.KEPT_FOLDER, chat._HIDDEN_INPUT)


if __name__ == "__main__":
    unittest.main()
