"""Offline checks for Muse Video 2 / Muse Image 2 support (v1.6.17). No account, network or Chromium."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def import_app(home):
    os.environ.update(MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home, MUSE2API_KEY="test-only")
    spec = importlib.util.spec_from_file_location("muse_v2_candidate", ROOT / "app.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main():
    with tempfile.TemporaryDirectory() as home:
        app = import_app(home)
        V = app.VideoRequest

        # 1. official model ids are listed and resolve to the web channels
        ids = {m["id"] for m in app.MODELS}
        assert {"muse-video-2.0", "muse-image-2.0", "muse-video", "muse-image"} <= ids
        for name, want in (("muse-video-2.0", "muse-video"), ("muse-video-2", "muse-video"),
                           ("Muse-Video-2.0", "muse-video"), ("muse-image-2.0", "muse-image"),
                           ("muse-image-2", "muse-image"), ("muse-video", "muse-video")):
            assert app.resolve_model(name) == want, (name, app.resolve_model(name))
        print("PASS: Muse Video 2 / Image 2 model ids and aliases")

        # 2. duration 4–30 s
        assert [app.video_seconds(x) for x in (None, 0, 2, 4, 10, 25, 30, 45)] == [6, 6, 4, 4, 10, 25, 30, 30]
        assert "时长严格为 25 秒" in app.build_video_prompt(V(prompt="x", duration=25, aspect_ratio="9:16"))
        assert "时长严格为 30 秒" in app.build_video_prompt(V(prompt="x", duration=60))
        print("PASS: duration clamps to 4–30 seconds")

        # 3. six aspect ratios
        cases = {"21:9": "21:9", "16:9": "16:9", "4:3": "4:3", "1:1": "1:1", "3:4": "3:4", "9:16": "9:16",
                 "square": "1:1", "portrait": "9:16", "landscape": "16:9", "1280x720": "16:9",
                 "720x1280": "9:16", "1080x1080": "1:1", "1440x1080": "4:3", "1080x1440": "3:4",
                 "2560x1080": "21:9", "3:2": "4:3", "": None, "auto": None}
        for text, want in cases.items():
            assert app.video_ratio(text, None) == want, (text, app.video_ratio(text, None))
            assert app.video_ratio(None, text) == want, ("size", text)
        for ratio, word in (("1:1", "1:1 square video"), ("4:3", "4:3 landscape video"),
                            ("3:4", "3:4 portrait video"), ("21:9", "21:9 ultra-wide")):
            assert word in app.build_video_prompt(V(prompt="x", aspect_ratio=ratio)), ratio
            assert word in app.build_video_prompt(V(prompt="x", aspect_ratio=ratio, images=["a"]), ["image"]), ratio
        vertical = app.build_video_prompt(V(prompt="x", size="9:16"))
        assert "9:16 vertical portrait video" in vertical
        assert "16:9 widescreen landscape video" in app.build_video_prompt(V(prompt="x", size="1920x1080"))
        assert "square" not in app.build_video_prompt(V(prompt="x"))
        print("PASS: all six Muse Video 2 aspect ratios reach the prompt")

        # 4. official @Image1 / @Video1 / @Audio1 tags
        tags = app.build_video_prompt(V(prompt="@Image2 walks into @Image1", images=["a", "b"]), ["image", "image"])
        assert "[图1] / @Image1 是第 1 个附件（图片）" in tags and "[图2] / @Image2 是第 2 个附件（图片）" in tags
        assert "各图片的用途以下面的描述为准" in tags
        mixed = app.build_video_prompt(V(prompt="x", images=["a"], videos=["v"], audios=["s"]),
                                       ["image", "video", "audio"])
        assert "@Video1 是第 2 个附件（视频）" in mixed and "@Audio1 是第 3 个附件（音频）" in mixed
        print("PASS: @Image/@Video/@Audio tags and legend")

        # 5. video_mode
        edit = app.build_video_prompt(V(prompt="make the dress red", videos=["v"], images=["i"], video_mode="edit"),
                                      ["video", "image"])
        assert "do not continue it" in edit and "这是视频编辑任务" in edit
        extend = app.build_video_prompt(V(prompt="she walks away", videos=["v"], video_mode="extend"), ["video"])
        assert "Continue seamlessly from the end of @Video1" in extend
        plain = app.build_video_prompt(V(prompt="x", videos=["v"]), ["video"])
        assert "do not continue it" not in plain and "Continue seamlessly" not in plain
        no_video = app.build_video_prompt(V(prompt="x", images=["i"], video_mode="edit"), ["image"])
        assert "do not continue it" not in no_video
        refs, kinds = app.videos_first(["img", "vid", "aud"], ["image", "video", "audio"])
        assert refs == ["vid", "img", "aud"] and kinds == ["video", "image", "audio"]
        print("PASS: video_mode edit / extend instructions and video-first ordering")

        # 6. duration-aware tiered default video timeout
        assert app.default_video_timeout(None, 420) == 420
        assert app.default_video_timeout(10, 420) == 420
        assert app.default_video_timeout(12, 420) == 420
        assert app.default_video_timeout(15, 420) == 600
        assert app.default_video_timeout(20, 420) == 600
        assert app.default_video_timeout(25, 420) == 840
        assert app.default_video_timeout(30, 420) == 840
        assert app.default_video_timeout(10, 900) == 900
        assert "时长严格为 20 秒" in app.build_video_prompt(V(prompt="x", seconds=20))
        print("PASS: duration-aware tiered video timeouts (420s / 600s / 840s)")

        # 7. >20s Chinese speech triggers sandbox 10-15s segmentation + ffmpeg stitch instruction
        zh_30_vo = app.build_video_prompt(V(
            prompt='[镜头1｜0-5s] {品牌女声画外音用中文说：“下午茶怕买到放久发硬的糕点。”}\n[镜头6｜25-30s] {品牌女声画外音用中文说：“把热乎蓬松的咸甜带回家。”}',
            duration=30, aspect_ratio="9:16"
        ))
        assert "长视频中文语音防乱码强制分段规范" in zh_30_vo and "15s+15s" in zh_30_vo
        zh_15_vo = app.build_video_prompt(V(
            prompt='[镜头1｜0-5s] {旁白说：“十五秒短片直出即可。”}', duration=15, aspect_ratio="9:16"
        ))
        assert "长视频中文语音防乱码强制分段规范" not in zh_15_vo
        zh_30_mute = app.build_video_prompt(V(
            prompt="【画面文字规则】画面里不要出现任何字幕、台词文字，台词只用声音说出来。\n航拍雪山云海日出延时摄影，全片无台词，画面中人物不出声，无说话口型，无对白",
            duration=30, aspect_ratio="16:9"
        ))
        assert "长视频中文语音防乱码强制分段规范" not in zh_30_mute
        en_30 = app.build_video_prompt(V(
            prompt='Host says: "Welcome back to our 30 second product review!"', duration=30, aspect_ratio="16:9"
        ))
        assert "长视频中文语音防乱码强制分段规范" not in en_30
        print("PASS: >20s Chinese speech sandbox segmentation rule (10-15s + ffmpeg stitch)")


if __name__ == "__main__":
    main()
