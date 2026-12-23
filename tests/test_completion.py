"""Synthetic media and fake process results only. No HTTP, playback or server."""
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from queue import Empty, Queue
from unittest.mock import Mock, patch

import m3u8dl

with patch('dotenv.load_dotenv'):
    import webui_interface as web


class CompletionTests(unittest.TestCase):
    def test_missing_segments_raise_without_cleanup(self):
        cls = m3u8dl.M3u8Download
        for count in (0, 10):
            def setup(obj, *_):
                obj._ts_sum = count
                obj._success_sum = max(0, count - 1)
            with self.subTest(count=count), tempfile.TemporaryDirectory() as td, \
                    patch.object(cls, 'get_m3u8_info', new=setup), \
                    patch.object(cls, 'updateSignatureLoop'), patch.object(cls, 'printStallStatusLoop'), \
                    patch.object(cls, 'delete_file') as clean, patch.object(cls, 'output_mp4') as merge, \
                    patch('m3u8dl.signal.signal'), patch('m3u8dl.utils.encryptURL'), \
                    patch('m3u8dl.utils.getSignature', return_value=(None, None)), \
                    patch('m3u8dl.urllib3.disable_warnings'), redirect_stdout(io.StringIO()):
                with self.assertRaises(RuntimeError):
                    cls('fake', td, 'no-output')
                merge.assert_not_called()
                clean.assert_not_called()

    def test_first_track_cannot_finish_full_task(self):
        q = Queue()
        with patch.object(web, 'g_father_queue', q):
            web.executor_progress_callback(10, 10, 2)
        self.assertNotEqual(q.get_nowait()['merge_status'], 2)

    def test_abnormal_exit_marks_failed_only_after_process_is_joined(self):
        for code, state in ((0, 2), (1, -1), (-9, -1)):
            task = dict(uuid='dummy', canceled=False, tot=4, cur=2, merge_status=1)
            process = Mock(exitcode=code)
            process.is_alive.return_value = False
            # 真实队列排空后 get_nowait 会抛 Empty；裸 Mock 永不抛会让
            # run_queued_task join 后的 while True 排空循环死转。
            queue = Mock()
            queue.get_nowait.side_effect = Empty
            with patch.object(web.multiprocessing, 'Process', return_value=process), \
                    patch.object(web.multiprocessing, 'Queue', return_value=queue):
                web.run_queued_task(task)
            process.join.assert_called_once()
            self.assertEqual(task['merge_status'], state)

    def test_audio_failure_is_bounded_and_does_not_replace_previous_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'audio.aac'
            path.write_bytes(b'old')
            for code in (200, 503):
                with patch('utils.getToken', return_value='dummy'), \
                        patch('utils.requests.get', return_value=Mock(status_code=code, content=b'')) as get, \
                        patch('utils.time.sleep'), self.assertRaises(RuntimeError):
                    web.utils.download_audio('fake', td, 'audio')
                self.assertLessEqual(get.call_count, 3)
                self.assertEqual(path.read_bytes(), b'old')

    def test_mux_publishes_nonempty_result_before_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            main, vga, out = [Path(td) / name for name in ('camera.mp4', 'vga.mp4', 'lesson.mkv')]
            main.write_bytes(b'cam')
            vga.write_bytes(b'vga')
            with patch('m3u8dl.utils.get_ffmpeg_command', return_value='ffmpeg'), \
                    patch('m3u8dl.run', side_effect=lambda cmd, **kw: Path(cmd[-1]).write_bytes(b'mkv')):
                m3u8dl.merge_to_mkv(str(main), str(vga), None, str(out))
            self.assertEqual(out.read_bytes(), b'mkv')
            self.assertFalse(main.exists() or vga.exists())

    def test_empty_mux_keeps_source_tracks(self):
        with tempfile.TemporaryDirectory() as td:
            main, vga, out = [Path(td) / name for name in ('camera.mp4', 'vga.mp4', 'lesson.mkv')]
            main.write_bytes(b'cam')
            vga.write_bytes(b'vga')
            with patch('m3u8dl.utils.get_ffmpeg_command', return_value='ffmpeg'), \
                    patch('m3u8dl.run', side_effect=lambda cmd, **kw: Path(cmd[-1]).touch()):
                with self.assertRaises(RuntimeError):
                    m3u8dl.merge_to_mkv(str(main), str(vga), None, str(out))
            self.assertTrue(main.exists() and vga.exists())
            self.assertFalse(out.exists())
