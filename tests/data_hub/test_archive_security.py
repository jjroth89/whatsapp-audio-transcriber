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
            self.assertTrue((src_dir / "_chat.txt").is_file())
            self.assertTrue((src_dir / "PTT-1.opus").is_file())

    def test_extensionless_zip_accepted_and_non_zip_file_rejected(self):
        chat = "01/01/2026, 10:00 - Ana: PTT-1.opus (arquivo anexado)\n"
        audio = b"synthetic-audio-bytes"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            extless_zip = _make_zip(
                root / "WhatsApp Chat with Example (2)",
                [
                    ("_chat.txt", chat.encode("utf-8"), None),
                    ("PTT-1.opus", audio, None),
                ],
            )
            staged = stage_local_source(extless_zip, root / "out_extless")
            self.assertEqual(staged.chat_path.name, "_chat.txt")
            self.assertEqual(staged.chat_path.read_text(encoding="utf-8"), chat)
            self.assertEqual((staged.media_dir / "PTT-1.opus").read_bytes(), audio)
            self.assertEqual(staged.file_count, 2)

            not_a_zip = root / "plain_file_no_ext"
            not_a_zip.write_bytes(b"not a zip archive")
            with self.assertRaisesRegex(ValueError, "source must be a local"):
                stage_local_source(not_a_zip, root / "out_bad")

    def test_reject_unsafe_zip_paths_symlinks_reserved_devices_and_nul_truncation(self):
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
            "CON",
            "NUL.txt",
            "sub/AUX.opus",
            "COM1.txt",
            "LPT9.pdf",
            "PRN",
            "chat.txt.",
            "file.opus ",
            "folder./_chat.txt",
        ]
        for raw in bad_paths:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError) as ctx:
                    validate_member_path(raw)
                # Sanitized errors must never echo untrusted filename strings.
                self.assertNotIn("evil.txt", str(ctx.exception))
                self.assertNotIn("secret", str(ctx.exception))

        # ZIP orig_filename NUL truncation defense.
        with self.assertRaisesRegex(ValueError, "null byte"):
            validate_member_path("_chat.txt", orig_name="_chat.txt\x00.evil")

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

            # Simulated ZIP header with orig_filename containing NUL byte truncation.
            nul_zip = root / "nul_trunc.zip"
            with zipfile.ZipFile(nul_zip, "w") as zf:
                zf.writestr("_chat.txt", b"01/01/2026, 10:00 - Ana: ok")
                zi = zipfile.ZipInfo("innocent.txt")
                zf.writestr(zi, b"payload")
            # Directly verify ZipInfo with orig_filename NUL raises on stage via ZipInfo subclass/attribute
            info = zipfile.ZipInfo("secret_target.txt\x00.png")
            self.assertNotEqual(info.orig_filename, info.filename)
            with self.assertRaisesRegex(ValueError, "null byte"):
                validate_member_path(info.filename, orig_name=info.orig_filename)

            reserved_zip = _make_zip(
                root / "reserved.zip",
                [("_chat.txt", b"01/01/2026, 10:00 - Ana: ok", None), ("sub/NUL.opus", b"1", None)],
            )
            with self.assertRaisesRegex(ValueError, "reserved device"):
                stage_zip_source(reserved_zip, root / "dest_res")

    def test_reject_duplicate_and_casefold_collisions_sanitized(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            zpath = _make_zip(
                root / "dup.zip",
                [
                    ("_chat.txt", b"01/01/2026, 10:00 - Ana: ok", None),
                    ("a/MediaSensitiveName.opus", b"1", None),
                    ("b/mediasensitivename.opus", b"2", None),
                ],
            )
            with self.assertRaisesRegex(ValueError, "duplicate") as ctx:
                stage_zip_source(zpath, root / "dest_dup")
            self.assertNotIn("MediaSensitiveName", str(ctx.exception))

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

    def test_reject_source_and_destination_symlinks_if_supported(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside = root / "outside_dir"
            outside.mkdir()
            (outside / "pwned.txt").write_text("outside", encoding="utf-8")

            # Source directory containing symlink file
            srcdir = root / "src"
            srcdir.mkdir()
            (srcdir / "_chat.txt").write_text("01/01/2026, 10:00 - Ana: ok", encoding="utf-8")
            link_target = srcdir / "leak.txt"
            try:
                os.symlink(outside / "pwned.txt", link_target)
            except (OSError, NotImplementedError):
                return
            with self.assertRaisesRegex(ValueError, "symlink"):
                stage_directory_source(srcdir, root / "dest_sym")

            # Destination media directory symlink rejection
            dest = root / "dest_media_sym"
            dest.mkdir()
            os.symlink(outside, dest / "media")
            zpath = _make_zip(
                root / "valid.zip",
                [("_chat.txt", b"01/01/2026, 10:00 - Ana: ok", None), ("att.opus", b"1", None)],
            )
            with self.assertRaisesRegex(ValueError, "symlink"):
                stage_zip_source(zpath, dest)
