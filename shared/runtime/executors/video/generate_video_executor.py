import json
import re
import subprocess
from pathlib import Path

from shared.config.settings import settings
from shared.runtime.executors.base.base_task_executor import (
    BaseTaskExecutor
)
from shared.runtime.contexts.chapter_runtime_context import (
    ChapterRuntimeContext
)
from shared.runtime.static_assets.mc_loop.mc_loop_asset_manager import (
    McLoopAssetManager
)
from shared.runtime.executors.video.services.video_layer_composer import (
    VideoLayerComposer,
    OverlayLayer
)
from shared.runtime.templates.reddit_story.python.html_template_renderer import (
    render_template
)
from shared.runtime.templates.reddit_story.python.generate_concat_txt import (
    generate_frames_concat_from_segments
)
from shared.runtime.artifacts.artifact_paths import (
    get_project_root,
    get_text_scroll_content_path
)
from shared.utils.chapter_title_cleaner import (
    clean_chapter_title
)


DEFAULT_TEMPLATE_NAME = "threads_tien_hiep"

_CHAPTER_HEADING_RE = re.compile(
    r"^\s*(?:chương\s*\d+|chapter\s*\d+|thứ\s*\d+\s*chương|第\s*\d+\s*章)\b",
    re.IGNORECASE
)
_EN_CHAPTER_PREFIX_RE = re.compile(
    r"^\s*chapter\s*\d+\s*[:：\-—、,.，]?\s*",
    re.IGNORECASE
)


class GenerateVideoExecutor(
    BaseTaskExecutor
):

    @staticmethod
    def _load_template_config(
        project_root: Path,
        template_name: str
    ) -> tuple[Path, dict]:
        template_dir = (
            project_root
            / "runtime"
            / "templates"
            / template_name
        )
        config_path = template_dir / "template.json"

        if config_path.exists():
            config = json.loads(
                config_path.read_text(encoding="utf-8")
            )
            html_file = config.get("html_file", "template.html")
            template_path = template_dir / html_file
        else:
            # Fallback tương thích ngược cho template cũ (vd: reddit_story)
            template_path = template_dir / "html" / "template.html"
            config = {
                "id": template_name,
                "html_file": "html/template.html",
                "overlays": {
                    "mc_video": {
                        "x": 961,
                        "y": 256,
                        "width": 264,
                        "height": -1,
                    }
                }
            }

        if not template_path.exists():
            raise FileNotFoundError(
                f"Template HTML not found for '{template_name}': {template_path}"
            )

        return template_path, config

    @staticmethod
    def _resolve_chapter_number(
        payload: dict,
        task,
        runtime_context: ChapterRuntimeContext
    ) -> str:
        raw = payload.get("chapter_number")
        if raw is None:
            raw = getattr(task, "chapter_number", None)
        if raw is None:
            raw = getattr(runtime_context, "chapter_number", None)

        if raw is None:
            return ""

        if isinstance(raw, float) and raw.is_integer():
            return str(int(raw))

        return str(raw).strip()

    @staticmethod
    def _resolve_chapter_title(
        payload: dict,
        segments: list[dict],
        chapter_number_str: str
    ) -> str:
        chap_int = None
        if chapter_number_str.isdigit():
            chap_int = int(chapter_number_str)

        raw_title = (
            payload.get("chapter_title")
            or payload.get("translated_title")
            or payload.get("translate_title")
        )

        # Fallback: tách từ segments[0] nếu nó là dòng tiêu đề chương
        if not raw_title and segments:
            first_line = str(segments[0].get("line_text") or "").strip()
            if first_line and _CHAPTER_HEADING_RE.match(first_line):
                raw_title = first_line

        if not raw_title:
            return ""

        cleaned = _EN_CHAPTER_PREFIX_RE.sub("", str(raw_title).strip())
        cleaned = clean_chapter_title(
            cleaned,
            chapter_number=chap_int,
            max_length=160
        )
        return cleaned

    @staticmethod
    def _resolve_bottom_notice(payload: dict) -> str:
        if "bottom_notice" in payload and payload.get("bottom_notice") is not None:
            return " ".join(str(payload.get("bottom_notice")).split())

        content_path = get_text_scroll_content_path()
        if content_path.exists():
            text = content_path.read_text(encoding="utf-8").strip()
            if text:
                return " ".join(text.split())

        return ""

    async def execute(
        self,
        task,
        runtime_context: ChapterRuntimeContext
    ):
        payload = task.payload or {}
        storage = runtime_context.artifact_storage
        workspace = Path(runtime_context.workspace_dir)

        # =====================================
        # PAYLOAD
        # =====================================

        title = payload.get("title")
        video_type = payload.get("type")
        number_eps = payload.get("number_eps")
        background_url = payload.get("background_url")
        youtube_channel_id = payload.get("youtube_channel_id")

        mc_name = payload.get("mc_name")
        mc_path = payload.get("mc_path")

        segments = payload.get("segments")
        duration = payload.get("duration")
        audio_input = payload.get("audio_input")

        channel_name = payload.get("channel_name")
        channel_id = payload.get("channel_id")  # Optional (template mới không hiển thị)
        channel_subs = payload.get("channel_subs")
        channel_avatar_url = payload.get("channel_avatar_url")

        required = {
            "title": title,
            "type": video_type,
            "number_eps": number_eps,
            "background_url": background_url,
            "youtube_channel_id": youtube_channel_id,
            "mc_name": mc_name,
            "mc_path": mc_path,
            "segments": segments,
            "duration": duration,
            "audio_input": audio_input,
            "channel_name": channel_name,
            "channel_subs": channel_subs,
            "channel_avatar_url": channel_avatar_url,
        }

        missing = [
            name
            for name, value in required.items()
            if value is None
        ]

        if missing:
            raise ValueError(
                "Missing video task payload fields: "
                + ", ".join(missing)
            )

        if isinstance(video_type, list):
            video_type = ", ".join(str(item) for item in video_type if item)

        # Ensure segments are sorted strictly by line_index
        segments = sorted(
            segments,
            key=lambda s: int(s.get("line_index", 0))
        )

        # Resolve các trường mới cho template threads_tien_hiep
        chapter_number = self._resolve_chapter_number(
            payload=payload,
            task=task,
            runtime_context=runtime_context
        )
        chapter_title = self._resolve_chapter_title(
            payload=payload,
            segments=segments,
            chapter_number_str=chapter_number
        )
        bottom_notice = self._resolve_bottom_notice(payload)

        # =====================================
        # LOCAL ARTIFACTS
        # =====================================

        rendered_html = (
            workspace / "rendered.html"
        )

        frames_dir = (
            workspace / "frames"
        )

        concat_path = (
            workspace / "concat.txt"
        )

        final_output = (
            workspace / "final.mp4"
        )

        # =====================================
        # 1. RENDER TEMPLATE FRAMES (PUPPETEER)
        # =====================================

        vr = getattr(settings, "video_render", None)
        num_workers = vr.num_workers if vr else 2
        jpeg_quality = vr.frame_jpeg_quality if vr else 70
        template_name = (
            payload.get("template_name")
            or (getattr(vr, "template_name", None) if vr else None)
            or DEFAULT_TEMPLATE_NAME
        )

        project_root = get_project_root()

        template_path, template_config = self._load_template_config(
            project_root=project_root,
            template_name=template_name
        )

        renderer_js = (
            project_root
            / "runtime"
            / "templates"
            / "reddit_story"
            / "js"
            / "renderer.js"
        )

        print(
            f"[GenerateVideoExecutor] Step 1/3 - Rendering frames "
            f"(Template: {template_name}, Workers: {num_workers}, Quality: {jpeg_quality})"
        )

        metadata = {
            "title": title,
            "number_eps": number_eps,
            "type": video_type,
            "background_url": background_url,
            "channel_name": channel_name,
            "channel_id": channel_id or "",
            "channel_subs": channel_subs,
            "channel_avatar_url": channel_avatar_url,
            "mc_name": mc_name,
            "chapter_number": chapter_number,
            "chapter_title": chapter_title,
            "bottom_notice": bottom_notice,
        }

        render_template(
            template_path=template_path,
            output_path=rendered_html,
            context=metadata
        )

        process = subprocess.run(
            [
                "node",
                str(renderer_js),
                str(frames_dir),
                str(rendered_html),
                str(num_workers),
                str(jpeg_quality)
            ],
            input=json.dumps(
                segments,
                ensure_ascii=False
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8"
        )

        if process.returncode != 0:
            raise RuntimeError(
                "[GenerateVideoExecutor] "
                "renderer.js failed\n\n"
                f"STDOUT:\n{process.stdout}\n\n"
                f"STDERR:\n{process.stderr}"
            )

        generate_frames_concat_from_segments(
            segments=segments,
            frames_dir=frames_dir,
            output_concat_path=concat_path
        )

        # =====================================
        # 2. PREPARE MC ASSET & AUDIO (ĐÃ LOẠI BỎ TEXT SCROLL)
        # =====================================

        print(
            "[GenerateVideoExecutor] "
            "Step 2/3 - Preparing MC layer and narration audio"
        )

        # MC video source (cached source, auto looped & scaled in ffmpeg)
        mc_manager = McLoopAssetManager(
            mc_path=mc_path,
            artifact_storage=storage
        )
        mc_source = await mc_manager.ensure_cache_exists()

        # Narration audio
        local_audio = Path(
            await storage.get_local_path(
                audio_input,
                workspace
            )
        )

        if not local_audio.exists():
            raise FileNotFoundError(
                f"Missing narration audio: {local_audio}"
            )

        # =====================================
        # 3. 1-PASS COMPOSITING (CHỈ GHÉP LAYER MC TỪ template.json)
        # =====================================

        mc_overlay_cfg = (
            template_config
            .get("overlays", {})
            .get("mc_video", {})
        )
        mc_x = int(mc_overlay_cfg.get("x", 984))
        mc_y = int(mc_overlay_cfg.get("y", 72))
        mc_width = mc_overlay_cfg.get("width", 264)
        mc_height = mc_overlay_cfg.get("height", -1)

        print(
            "[GenerateVideoExecutor] "
            f"Step 3/3 - 1-Pass Direct Rendering to final.mp4 "
            f"(MC overlay: x={mc_x}, y={mc_y}, w={mc_width}, h={mc_height})"
        )

        composer = VideoLayerComposer()

        composer.compose(
            base_video=str(concat_path),
            overlays=[
                OverlayLayer(
                    path=str(mc_source),
                    x=mc_x,
                    y=mc_y,
                    width=mc_width,
                    height=mc_height
                )
            ],
            audio_path=str(local_audio),
            output_path=str(final_output),
            use_gpu=runtime_context.gpu_available
        )

        # =====================================
        # VALIDATE FINAL OUTPUT
        # =====================================

        if not final_output.exists():
            raise FileNotFoundError(
                "Final video not generated"
            )

        if final_output.stat().st_size <= 0:
            raise ValueError(
                "Final video empty"
            )

        # =====================================
        # UPLOAD FINAL ARTIFACT (STREAMING)
        # =====================================

        if hasattr(storage, "upload_file"):
            await storage.upload_file(
                runtime_context.final_video_path,
                str(final_output)
            )
        else:
            await storage.write_bytes(
                runtime_context.final_video_path,
                final_output.read_bytes()
            )

        print(
            "[GenerateVideoExecutor] "
            f"Completed: "
            f"{runtime_context.final_video_path}"
        )

        # =====================================
        # RESULT
        # =====================================

        return {
            "output_path": (
                runtime_context.final_video_path
            )
        }
