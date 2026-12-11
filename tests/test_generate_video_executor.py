import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from shared.runtime.artifacts.artifact_paths import get_text_scroll_content_path
from shared.runtime.executors.video.generate_video_executor import (
    DEFAULT_TEMPLATE_NAME,
    GenerateVideoExecutor,
)


class FakeStorage:
    def __init__(self, audio_path: Path):
        self.audio_path = audio_path
        self.uploaded = {}

    async def get_local_path(self, remote_path: str, workspace: Path):
        return str(self.audio_path)

    async def upload_file(self, remote_path: str, local_path: str):
        self.uploaded[remote_path] = Path(local_path).read_bytes()


def _base_payload(**overrides):
    data = {
        "title": "Đứa Trẻ Chăn Trâu Mang Ngũ Linh Căn",
        "type": "Tiên hiệp, Huyền huyễn, Phàm nhân lưu",
        "number_eps": 7,
        "background_url": "https://example.com/bg.jpg",
        "youtube_channel_id": "UC123456",
        "mc_name": "MC Tiểu Linh",
        "mc_path": "mc/tieu_linh.mp4",
        "segments": [
            {"line_index": 0, "line_text": "Chương 12: Ngũ Linh Căn Thức Tỉnh", "duration": 2.0},
            {"line_index": 1, "line_text": "Trời vừa hửng sáng trên núi Thanh Vân.", "duration": 2.5},
        ],
        "duration": 4.5,
        "audio_input": "audio/ch12.wav",
        "channel_name": "Vi Tiếu Hùng Audio",
        "channel_subs": "2.430 Người đăng ký",
        "channel_avatar_url": "https://example.com/avatar.jpg",
    }
    data.update(overrides)
    return data


def _make_task(payload: dict, chapter_number=None):
    return SimpleNamespace(
        id="task-video-1",
        task_type="video",
        chapter_number=chapter_number,
        payload=payload,
    )


def _make_context(workspace: Path, storage: FakeStorage, chapter_number=12):
    return SimpleNamespace(
        artifact_storage=storage,
        workspace_dir=workspace,
        chapter_number=chapter_number,
        gpu_available=False,
        final_video_path="batches/b1/chapters/12/video/final/final.mp4",
    )


class GenerateVideoExecutorTests(unittest.IsolatedAsyncioTestCase):
    async def test_uses_threads_tien_hiep_no_text_scroll_and_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            audio_file = workspace / "narration.wav"
            audio_file.write_bytes(b"RIFFdummywav")
            mc_file = workspace / "mc.mp4"
            mc_file.write_bytes(b"dummymc")

            storage = FakeStorage(audio_file)
            ctx = _make_context(workspace, storage, chapter_number=12)
            # Không truyền channel_id, chapter_number, chapter_title, bottom_notice
            task = _make_task(_base_payload())

            executor = GenerateVideoExecutor()
            captured_compose_kwargs = {}

            def fake_subprocess_run(cmd, **kwargs):
                frames_dir = Path(cmd[2])
                frames_dir.mkdir(parents=True, exist_ok=True)
                for idx in range(2):
                    (frames_dir / f"frame{idx:04d}.jpg").write_bytes(b"jpg")
                return SimpleNamespace(returncode=0, stdout="ok", stderr="")

            def fake_compose(**kwargs):
                captured_compose_kwargs.update(kwargs)
                Path(kwargs["output_path"]).write_bytes(b"mp4bytes")
                return kwargs["output_path"]

            with (
                patch("shared.runtime.executors.video.generate_video_executor.subprocess.run", side_effect=fake_subprocess_run),
                patch("shared.runtime.executors.video.generate_video_executor.McLoopAssetManager") as mock_mc_cls,
                patch("shared.runtime.executors.video.generate_video_executor.VideoLayerComposer") as mock_composer_cls,
            ):
                mock_mc_cls.return_value.ensure_cache_exists = AsyncMock(return_value=mc_file)
                mock_composer_cls.return_value.compose.side_effect = fake_compose

                result = await executor.execute(task, ctx)

            self.assertEqual(result["output_path"], ctx.final_video_path)
            self.assertIn(ctx.final_video_path, storage.uploaded)

            # 1. Kiểm tra rendered.html đã điền đúng tất cả placeholder của threads_tien_hiep
            rendered = (workspace / "rendered.html").read_text(encoding="utf-8")
            self.assertIn("Vi Tiếu Hùng Audio", rendered)
            self.assertIn("2.430 Người đăng ký", rendered)
            self.assertIn("Đứa Trẻ Chăn Trâu Mang Ngũ Linh Căn", rendered)
            self.assertIn("Tập 7", rendered)
            self.assertIn("Chương 12", rendered)
            self.assertIn("Ngũ Linh Căn Thức Tỉnh", rendered)
            self.assertIn("MC Tiểu Linh", rendered)
            self.assertIn("window.highlightSegment", rendered)
            self.assertIn("data:image/jpeg;base64,", rendered)

            # bottom_notice phải fallback từ text_scroll_content.txt
            expected_notice = " ".join(
                get_text_scroll_content_path().read_text(encoding="utf-8").split()
            )
            self.assertIn(expected_notice, rendered)

            # Không còn sót placeholder nào ngoài {{LINES}} (do renderer.js thay)
            for key in [
                "{{title}}",
                "{{number_eps}}",
                "{{type}}",
                "{{background_url}}",
                "{{channel_name}}",
                "{{channel_subs}}",
                "{{channel_avatar_url}}",
                "{{mc_name}}",
                "{{chapter_number}}",
                "{{chapter_title}}",
                "{{bottom_notice}}",
            ]:
                self.assertNotIn(key, rendered)
            self.assertIn("{{LINES}}", rendered)

            # 2. Kiểm tra FFmpeg chỉ ghép DUY NHẤT 1 lớp overlay là MC với tọa độ từ template.json
            overlays = captured_compose_kwargs["overlays"]
            self.assertEqual(len(overlays), 1)
            mc_layer = overlays[0]
            self.assertEqual(mc_layer.path, str(mc_file))
            self.assertEqual(mc_layer.x, 984)
            self.assertEqual(mc_layer.y, 72)
            self.assertEqual(mc_layer.width, 264)
            self.assertEqual(mc_layer.height, -1)

    async def test_explicit_payload_overrides_chapter_and_bottom_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            audio_file = workspace / "narration.wav"
            audio_file.write_bytes(b"RIFFdummywav")
            mc_file = workspace / "mc.mp4"
            mc_file.write_bytes(b"dummymc")

            storage = FakeStorage(audio_file)
            ctx = _make_context(workspace, storage, chapter_number=99)
            task = _make_task(
                _base_payload(
                    type=["Tiên hiệp", "Phàm nhân lưu"],
                    chapter_number=25,
                    chapter_title="Chương 25: Đột Phá Trúc Cơ",
                    bottom_notice="Thông báo riêng của kênh A - Lịch phát sóng 20h mỗi tối!",
                    segments=[
                        {"line_index": 0, "line_text": "Câu chuyện bắt đầu trong đêm mưa.", "duration": 2.0}
                    ],
                )
            )

            executor = GenerateVideoExecutor()

            def fake_subprocess_run(cmd, **kwargs):
                frames_dir = Path(cmd[2])
                frames_dir.mkdir(parents=True, exist_ok=True)
                (frames_dir / "frame0000.jpg").write_bytes(b"jpg")
                return SimpleNamespace(returncode=0, stdout="ok", stderr="")

            def fake_compose(**kwargs):
                Path(kwargs["output_path"]).write_bytes(b"mp4bytes")
                return kwargs["output_path"]

            with (
                patch("shared.runtime.executors.video.generate_video_executor.subprocess.run", side_effect=fake_subprocess_run),
                patch("shared.runtime.executors.video.generate_video_executor.McLoopAssetManager") as mock_mc_cls,
                patch("shared.runtime.executors.video.generate_video_executor.VideoLayerComposer") as mock_composer_cls,
            ):
                mock_mc_cls.return_value.ensure_cache_exists = AsyncMock(return_value=mc_file)
                mock_composer_cls.return_value.compose.side_effect = fake_compose

                await executor.execute(task, ctx)

            rendered = (workspace / "rendered.html").read_text(encoding="utf-8")
            self.assertIn("Tiên hiệp, Phàm nhân lưu", rendered)
            self.assertIn("Chương 25", rendered)
            self.assertIn("Đột Phá Trúc Cơ", rendered)
            self.assertNotIn("Chương 25: Đột Phá Trúc Cơ", rendered)
            self.assertIn("Thông báo riêng của kênh A - Lịch phát sóng 20h mỗi tối!", rendered)

    async def test_missing_required_field_raises_value_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            storage = FakeStorage(workspace / "narration.wav")
            ctx = _make_context(workspace, storage)
            payload = _base_payload()
            del payload["channel_subs"]
            task = _make_task(payload)

            executor = GenerateVideoExecutor()
            with self.assertRaises(ValueError) as cm:
                await executor.execute(task, ctx)

            self.assertIn("channel_subs", str(cm.exception))

    async def test_legacy_template_fallback_reads_legacy_mc_coords(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            audio_file = workspace / "narration.wav"
            audio_file.write_bytes(b"RIFFdummywav")
            mc_file = workspace / "mc.mp4"
            mc_file.write_bytes(b"dummymc")

            storage = FakeStorage(audio_file)
            ctx = _make_context(workspace, storage)
            task = _make_task(_base_payload(template_name="reddit_story"))

            executor = GenerateVideoExecutor()
            captured_overlays = []

            def fake_subprocess_run(cmd, **kwargs):
                frames_dir = Path(cmd[2])
                frames_dir.mkdir(parents=True, exist_ok=True)
                for idx in range(2):
                    (frames_dir / f"frame{idx:04d}.jpg").write_bytes(b"jpg")
                return SimpleNamespace(returncode=0, stdout="ok", stderr="")

            def fake_compose(**kwargs):
                captured_overlays.extend(kwargs["overlays"])
                Path(kwargs["output_path"]).write_bytes(b"mp4bytes")
                return kwargs["output_path"]

            with (
                patch("shared.runtime.executors.video.generate_video_executor.subprocess.run", side_effect=fake_subprocess_run),
                patch("shared.runtime.executors.video.generate_video_executor.McLoopAssetManager") as mock_mc_cls,
                patch("shared.runtime.executors.video.generate_video_executor.VideoLayerComposer") as mock_composer_cls,
            ):
                mock_mc_cls.return_value.ensure_cache_exists = AsyncMock(return_value=mc_file)
                mock_composer_cls.return_value.compose.side_effect = fake_compose

                await executor.execute(task, ctx)

            self.assertEqual(len(captured_overlays), 1)
            self.assertEqual(captured_overlays[0].x, 961)
            self.assertEqual(captured_overlays[0].y, 256)

    def test_template_json_matches_expected_defaults(self):
        executor = GenerateVideoExecutor()
        from shared.runtime.artifacts.artifact_paths import get_project_root

        path, cfg = executor._load_template_config(
            get_project_root(),
            DEFAULT_TEMPLATE_NAME,
        )
        self.assertTrue(path.exists())
        self.assertEqual(cfg["id"], "threads_tien_hiep")
        self.assertEqual(cfg["overlays"]["mc_video"]["x"], 984)
        self.assertEqual(cfg["overlays"]["mc_video"]["y"], 72)
        self.assertEqual(cfg["overlays"]["mc_video"]["width"], 264)
        self.assertEqual(cfg["overlays"]["mc_video"]["height"], -1)


if __name__ == "__main__":
    unittest.main()
