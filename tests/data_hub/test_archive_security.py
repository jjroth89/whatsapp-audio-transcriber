"""Security and boundary tests for `wat-sync` local ZIP/folder archive staging."""
from __future__ import annotations

import os
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path

from whatsapp_transcriber.data_hub.archive_extract import (
    stage_directory_source,
    stage_local_source,
    stage_zip_source,
    validate_member_path,
)


def _make_zip(path: Path, entries: list[tuple[str, bytes, int | None]]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for arcname, data, ext_attr in entries:
            info = zipfile.ZipInfo(arcname)
            if ext_attr is not None:
                info.external_attr = ext_attr
            zf.writestr(info, data)
    return path


class ArchiveSecurityTests(unittest.TestCase):
    def test_valid_nested_zip_and_directory_stage(self):
        chat = "01/01/2026, 10:00 - Ana: PTT-1.opus (arquivo anexado)\n"
        audio = b"synthetic-audio-bytes"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            zpath = _make_zip(
                root / "export.zip",
                [
                    ("WhatsApp Chat - Test/", b"", None),
                    ("WhatsApp Chat - Test/_chat.txt", chat.encode("utf-8"), None),
                    ("WhatsApp Chat - Test/PTT-1.opus", audio, None),
                ],
            )
            staged = stage_local_source(zpath, root / "out_zip")
            self.assertEqual(staged.chat_path.name, "_chat.txt")
            self.assertEqual(staged.chat_path.read_text(encoding="utf-8"), chat)
            self.assertEqual((staged.media_dir / "PTT-1.opus").read_bytes(), audio)
            self.assertEqual(staged.file_count, 2)

            src_dir = root / "folder_in"
            src_dir.mkdir()
            (src_dir / "_chat.txt").write_text(chat, encoding="utf-8")
            (src_dir / "PTT-1.opus").write_bytes(audio)
            staged_dir = stage_local_source(src_dir, root / "out_dir")
            self.assertEqual(staged_dir.chat_path.read_text(encoding="utf-8"), chat)
            self.assertEqual((staged_dir.media_dir / "PTT-1.opus").read_bytes(), audio)
            # Originals untouched.
            self.assertTrue((src_dir / "_chat.txt").is_file())
            self.assertTrue((src_dir / "PTT-1.opus").is_file())

    def test_reject_unsafe_zip_paths_and_symlinks(self):
        bad_paths = [
            "../evil.txt",
            "sub/../../evil.txt",
            "/etc/passwd",
            "\\Windows\\System32\\evil.txt",
            "//server/share/evil.txt",
            "\\\\server\\share\\evil.txt",
            "C:evil.txt",
            "D:/evil.txt",
            "sub\\nested.txt",
            "chat\x00.txt",
            "./dot.txt",
        ]
        for raw in bad_paths:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    validate_member_path(raw)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            traversal_zip = _make_zip(
                root / "traversal.zip",
                [("_chat.txt", b"01/01/2026, 10:00 - Ana: ok", None), ("../escape.txt", b"x", None)],
            )
            with self.assertRaises(ValueError):
                stage_zip_source(traversal_zip, root / "dest1")

            symlink_zip = _make_zip(
                root / "symlink.zip",
                [
                    ("_chat.txt", b"01/01/2026, 10:00 - Ana: ok", None),
                    ("link.txt", b"/etc/passwd", (stat.S_IFLNK | 0o777) << 16),
                ],
            )
            with self.assertRaises(ValueError):
                stage_zip_source(symlink_zip, root / "dest2")

    def test_reject_duplicate_and_casefold_collisions(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            zpath = _make_zip(
                root / "dup.zip",
                [
                    ("_chat.txt", b"01/01/2026, 10:00 - Ana: ok", None),
                    ("a/Media.opus", b"1", None),
                    ("b/media.opus", b"2", None),
                ],
            )
            with self.assertRaisesRegex(ValueError, "duplicate"):
                stage_zip_source(zpath, root / "dest_dup")

            srcdir = root / "dup_dir"
            (srcdir / "sub1").mkdir(parents=True)
            (srcdir / "sub2").mkdir(parents=True)
            (srcdir / "_chat.txt").write_text("01/01/2026, 10:00 - Ana: ok", encoding="utf-8")
            (srcdir / "sub1" / "File.pdf").write_bytes(b"%PDF")
            (srcdir / "sub2" / "file.pdf").write_bytes(b"%PDF")
            with self.assertRaisesRegex(ValueError, "duplicate"):
                stage_directory_source(srcdir, root / "dest_dir_dup")

    def test_reject_size_and_entry_bounds(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            big_zip = _make_zip(
                root / "big.zip",
                [("_chat.txt", b"01/01/2026, 10:00 - Ana: ok", None), ("blob.bin", b"x" * 2048, None)],
            )
            with self.assertRaisesRegex(ValueError, "size bound"):
                stage_zip_source(big_zip, root / "d1", max_member_bytes=1024)
            with self.assertRaisesRegex(ValueError, "total uncompressed"):
                stage_zip_source(big_zip, root / "d2", max_total_bytes=1024)
            with self.assertRaisesRegex(ValueError, "entry count"):
                stage_zip_source(big_zip, root / "d3", max_entries=1)

    def test_reject_missing_or_ambiguous_chat_txt(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            empty_txt = _make_zip(root / "no_chat.zip", [("audio.opus", b"123", None)])
            with self.assertRaisesRegex(ValueError, "WhatsApp .txt"):
                stage_zip_source(empty_txt, root / "d1")

            multi_txt = _make_zip(
                root / "multi.zip",
                [("chat1.txt", b"a", None), ("chat2.txt", b"b", None)],
            )
            with self.assertRaisesRegex(ValueError, "WhatsApp .txt"):
                stage_zip_source(multi_txt, root / "d2")

    def test_reject_symlink_in_directory_if_supported(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside = root / "outside.txt"
            outside.write_text("secret", encoding="utf-8")
            srcdir = root / "src"
            srcdir.mkdir()
            (srcdir / "_chat.txt").write_text("01/01/2026, 10:00 - Ana: ok", encoding="utf-8")
            link_target = srcdir / "leak.txt"
            try:
                os.symlink(outside, link_target)
            except (OSError, NotImplementedError):
                # Windows non-Developer Mode may disallow file symlinks; test Zip symlink already verifies mode check.
                return
            with self.assertRaisesRegex(ValueError, "symlink"):
                stage_directory_source(srcdir, root / "dest_sym")
