"""Deterministic regression for successful media text preceding a late video.

Run directly. --probe PATH prints the same fixture outcomes for any engine source.
No account, network, browser, sleeps, or third-party test framework is required.
"""
import ast
import json
from pathlib import Path
import re
import sys
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]


def load_waiter(path):
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    engine = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MuseEngine")
    names = {"_wait_attachment", "_clean_model_text", "_media_refusal_text", "_media_status_pending",
             "_media_progress_pending", "_media_completion_claim", "_media_service_busy",
             "_media_quota_exhausted", "_click_builtin_option", "_open_video_viewer"}
    methods = [n for n in engine.body if (isinstance(n, ast.FunctionDef) and n.name in names) or (
        isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and (
            t.id.startswith("_SERVICE_BUSY") or t.id.startswith("_QUOTA_EXHAUSTED")
            or t.id.startswith("_MEDIA_") or t.id == "_COMPLETION_CLAIM_GRACE_SEC")
                                          for t in n.targets))]
    module = ast.Module(body=[
        ast.ClassDef(name="MuseGenerationError", bases=[ast.Name(id="RuntimeError", ctx=ast.Load())],
                     keywords=[], body=[ast.Pass()], decorator_list=[]),
        ast.ClassDef(name="MuseDeliveryError", bases=[ast.Name(id="MuseGenerationError", ctx=ast.Load())],
                     keywords=[], body=[ast.Pass()], decorator_list=[]),
        ast.ClassDef(name="MuseModelRefusalError", bases=[ast.Name(id="MuseGenerationError", ctx=ast.Load())],
                     keywords=[], body=[ast.Pass()], decorator_list=[]),
        ast.ClassDef(name="MuseServiceBusyError", bases=[ast.Name(id="MuseGenerationError", ctx=ast.Load())],
                     keywords=[], body=[ast.Pass()], decorator_list=[]),
        ast.ClassDef(name="MuseQuotaExhaustedError", bases=[ast.Name(id="MuseGenerationError", ctx=ast.Load())],
                     keywords=[], body=[ast.Pass()], decorator_list=[]),
        ast.ClassDef(name="Waiter", bases=[], keywords=[], body=methods, decorator_list=[]),
    ], type_ignores=[])
    scope = {"re": re, "json": json,
             "log": SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None,
                                    debug=lambda *a, **k: None)}
    exec(compile(ast.fix_missing_locations(module), str(path), "exec"), scope)
    return scope


def scenario(source, text, ready_at=25, timeout=90, later_text=None, stop_until=0, cover=False,
             viewer=None, option_click="", wrapper=False, card=None, tail=None):
    scope = load_waiter(source)
    clock = SimpleNamespace(now=0.0)
    def sleep(seconds):
        clock.now += seconds
    scope["time"] = SimpleNamespace(time=lambda: clock.now, sleep=sleep)
    waiter = scope["Waiter"]()
    def state(_script):
        current = later_text[1] if later_text and clock.now >= later_text[0] else text
        return json.dumps({"cnt": 1, "txt": current, "tail": current if tail is None else tail,
                           "stop": clock.now < stop_until, "path": "/thread/fixture"})
    waiter.page = SimpleNamespace(js=state)
    waiter._scroll_bottom = lambda: None
    def attachments():
        if ready_at is not None and clock.now >= ready_at:
            return [{"tid": "hatch-chat-attachment-presentation-video", "src": "blob:result",
                     "vSrc": "blob:result", "hasVideo": True, "w": 720, "h": 1280}]
        if card:
            return [card]
        if cover:
            return [{"tid": "hatch-chat-attachment-presentation-video", "src": "blob:cover",
                     "vSrc": "", "hasVideo": False, "w": 720, "h": 1280,
                     "videoWrapper": wrapper}]
        return []
    waiter.attachments = attachments
    # 2026-12-13 起聊天里视频只画封面：查看器给出真源才算命中；助手只回文字并给出
    # 通道选项时由 _click_builtin_option 兜底（这里用桩记录调用次数）。
    option_calls = []
    waiter._open_video_viewer = lambda poster: viewer
    def click_option():
        option_calls.append(clock.now)
        return option_click
    waiter._click_builtin_option = click_option
    try:
        result = waiter._wait_attachment("", timeout, "video")
        outcome = "video" if result and result.get("vSrc") else "timeout"
        return {"outcome": outcome, "elapsed": round(clock.now, 1),
                "vSrc": (result or {}).get("vSrc"), "option_calls": len(option_calls)}
    except scope["MuseGenerationError"] as exc:
        return {"outcome": type(exc).__name__, "elapsed": round(clock.now, 1), "error": str(exc),
                "option_calls": len(option_calls)}


def cases(source):
    cn = "视频已生成，规格正好：720x1280 竖屏、时长 6 秒。 Video not found"
    first_frame = "已按你本轮上传的那张图作为第一帧生成，未做任何后期处理。 已核对：720x1280，9:16 竖屏，时长 10.00 秒。"
    en = "The video has been generated successfully. Video not found"
    result = {}
    for label, text in (("cn_claim", cn), ("cn_claim_first_frame", first_frame),
                        ("cn_ready", "视频生成好了，时长6秒。"),
                        ("cn_deliverable_ready", "全新生成 6 秒视频，不参考历史内容。 成品好了：6 秒视频里，一颗光泽的蓝色球在干净的白色地板上平稳滚动，无人物、无文字、无对白。"),
                        ("cn_short", "已生成，等待附件加载。"),
                        ("en_claim", en), ("en_ready", "Your video is ready."),
                        ("verified_report", "verified generated artifact")):
        for delay in (15, 25, 30):
            result[f"{label}_{delay}"] = scenario(source, text, ready_at=delay)
    result["claim_no_attachment"] = scenario(source, cn, ready_at=None, timeout=90)
    result["deliverable_no_attachment"] = scenario(
        source,
        "全新生成 6 秒视频，不参考历史内容。 成品好了：6 秒视频里，一颗光泽的蓝色球在干净的白色地板上平稳滚动。",
        ready_at=None, timeout=90,
    )
    result["first_frame_no_attachment"] = scenario(source, first_frame, ready_at=None, timeout=90)
    result["claim_only_cover"] = scenario(source, cn, ready_at=None, timeout=45, cover=True)
    # 新版封面附件（data-hatch-video-wrapper）：查看器取到真源才交付，取不到继续等到超时
    result["cover_viewer_resolved"] = scenario(source, cn, ready_at=None, timeout=45, cover=True,
                                               wrapper=True,
                                               viewer={"src": "blob:viewer", "w": 1280, "h": 720})
    result["cover_viewer_unavailable"] = scenario(source, cn, ready_at=None, timeout=45, cover=True,
                                                  wrapper=True, viewer=None)
    # 助手只回文字并给出「改用内置通道」选项：应自动点一次，而不是干等
    option_text = ("你选一种处理方式即可：等 Muse 通道可用再生成这条小猫视频 "
                   "仅这条小猫视频允许改用内置通道生成")
    result["builtin_option_clicked"] = scenario(source, option_text, ready_at=None, timeout=45,
                                                option_click="仅这条小猫视频允许改用内置通道生成")
    result["builtin_option_absent"] = scenario(source, option_text, ready_at=None, timeout=45)
    result["stop_lifecycle"] = scenario(source, cn, ready_at=30, stop_until=20)
    quota_reply = "这条现在还是生成不了：内置视频通道的滚动 24 小时额度仍在耗尽周期内，额度恢复后自动生成并交付这一版。"
    result["quota_exhausted_fast_fail"] = scenario(source, quota_reply, ready_at=None, timeout=45,
                                                   option_click="额度恢复后自动生成并交付这一版")
    result["quota_recovered_not_false_positive"] = scenario(
        source, "滚动 24 小时视频额度已恢复，视频已生成，等待附件加载。", ready_at=20)
    refusal = "视频没生成成功：你这个账号所在的国家/地区目前不支持视频生成。"
    result["explicit_refusal"] = scenario(source, refusal)
    result["claim_then_refusal"] = scenario(source, cn, later_text=(12, refusal))
    for label, text in (
        ("negated_cn", "视频没有生成成功，请重新尝试。"),
        ("first_frame_prompt_only", "已按你上传的那张图作为第一帧生成提示词。"),
        ("first_frame_question", "是否已按你上传的那张图作为第一帧生成？"),
        ("first_frame_delivery_failed", "已按你上传的那张图作为第一帧生成，但未能提供视频。"),
        ("negated_en", "The video has not been generated successfully. Please try again."),
        ("negated_contraction", "Your video hasn't been generated. Please try again."),
        ("negated_could_not", "The video could not be generated."),
        ("negated_couldnt", "The video couldn't be generated."),
        ("negated_none", "No video has been generated."),
        ("claim_then_upload_failed", "The video was generated, but the upload failed."),
        ("failed_after_claim", "视频已生成，但随后处理失败，无法提供视频。"),
    ):
        result[label] = scenario(source, text)
    return result


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--probe":
        print(json.dumps(cases(sys.argv[2]), ensure_ascii=False, sort_keys=True))
        return
    source = ROOT / "engine.py"
    # #98: the first assistant bubble can be a progress acknowledgement.
    notices = [
        "好的，正在按你的 brief 生成：16:9 横屏、严格 5 秒，橙色小猫在阳光明媚的草地上慢慢走动，纯文本全新生成、不参考任何历史图片。 生成完成后我会直接把成品视频发给你。",
        "收到，正在生成这段 5 秒横屏视频。",
        "正在生成，16:9 横屏、5 秒，橙色小猫在阳光明媚的草地上慢慢走动。生成好了我直接发给你。",
        "已按纯文本全新生成启动，完成后交付。",
        "I'm generating your video now.",
        "已按分镜脚本拆分为两段（15s+15s）启动生成，完成后用 ffmpeg 拼接交付。",
        "第 1 段已生成，正在继续生成第 2 段并用 ffmpeg 无缝拼接，完成后直接发给你。",
    ]
    for notice, delay in zip(notices, [100, 450, 120, 80, 300, 240, 260]):
        v = scenario(source, notice, ready_at=delay, timeout=600, tail="上一轮：已达到上限")
        assert v["outcome"] == "video" and v["elapsed"] >= delay, v
    assert scenario(source, notices[0], ready_at=None)["outcome"] == "timeout"
    placeholder = {"tid": "hatch-chat-attachment-presentation-video", "src": ""}
    doc = {"tid": "hatch-chat-attachment-presentation-file", "src": "blob:brief"}
    assert scenario(source, "请查看附件", card=placeholder)["outcome"] == "video"
    assert scenario(source, "请查看附件", ready_at=None, card=placeholder)["outcome"] == "timeout"
    for text, outcome in [
        ("已按你的要求生成脚本，以下是分镜清单。", "MuseModelRefusalError"),
        ("已开始生成视频，但服务暂时不可用。", "MuseServiceBusyError"),
        ("已按要求生成视频，但未能提供视频。", "MuseModelRefusalError"),
        ("需要我按这个方案生成视频吗？", "MuseModelRefusalError"),
        ("Scheduled task: generating your video", "MuseGenerationError"),
        ("This message couldn’t be displayed.", "MuseGenerationError"),
        ("视频生成失败。", "MuseModelRefusalError"),
        ("Muse: You've reached your weekly video generation limit. Upgrade now to create more videos.", "MuseQuotaExhaustedError"),
        ("本周视频生成次数已达到上限", "MuseQuotaExhaustedError"),
    ]:
        v = scenario(source, notices[0], later_text=(15, text), ready_at=None, card=doc)
        assert v["outcome"] == outcome and 15 <= v["elapsed"] < 30, (text, v)
        if outcome == "MuseQuotaExhaustedError":
            assert "周额度" in v["error"], v
    print("PASS: progress, 450s delivery, placeholder, document, weekly limit and later errors")
    result = cases(source)
    for name, item in result.items():
        if name.startswith(("cn_claim_", "cn_ready_", "cn_deliverable_ready_", "cn_short_", "en_claim_", "en_ready_", "verified_report_")):
            assert item["outcome"] == "video", (name, item)
            assert item["elapsed"] >= int(name.rsplit("_", 1)[1]), (name, item)
        elif name in ("claim_no_attachment", "deliverable_no_attachment", "first_frame_no_attachment"):
            # Completion claim with no video card after 30s grace window raises retryable MuseGenerationError
            assert item["outcome"] == "MuseGenerationError", (name, item)
            assert 30 <= item["elapsed"] < 35, (name, item)
        elif name in ("claim_only_cover", "cover_viewer_unavailable"):
            assert item["outcome"] == "timeout" and 45 <= item["elapsed"] < 46, (name, item)
        elif name == "cover_viewer_resolved":
            assert item["outcome"] == "video" and item["vSrc"] == "blob:viewer", (name, item)
        elif name == "builtin_option_clicked":
            # 桩里助手永远不回应，所以会点到上限 3 次；真实页面点一次助手就会接着生成
            assert item["option_calls"] == 3, (name, item)
        elif name == "builtin_option_absent":
            # 没有可点的选项时只做有限次探测（每 3 秒一次），不能每轮都查
            assert 1 <= item["option_calls"] <= 4, (name, item)
        elif name == "stop_lifecycle":
            assert item["outcome"] == "video" and item["elapsed"] >= 30, (name, item)
        elif name == "quota_exhausted_fast_fail":
            assert item["outcome"] == "MuseQuotaExhaustedError" and item["elapsed"] < 15, (name, item)
            assert item["option_calls"] == 0, (name, item)
        elif name == "quota_recovered_not_false_positive":
            assert item["outcome"] == "video" and item["elapsed"] >= 20, (name, item)
        else:
            assert item["outcome"] == "MuseModelRefusalError", (name, item)
            assert item["elapsed"] < 25, (name, item)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    print(f"PASS: {len(result)} late-video, deadline, cover and refusal cases")


if __name__ == "__main__":
    main()
