"""Offline regression for muse.ai lazy video cards (2026-12, isolated Chromium, no account/API):
the chat shows a poster-only card with data-hatch-video-wrapper and an aria-label carrying "*.mp4";
the real <video> mounts only in the fullscreen viewer. Video tasks must open the card, read the
viewer's video, retry when byte extraction fails, and never deliver the poster still."""
import importlib.util, json, os, shutil, socket, struct, sys, tempfile, time, zlib
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
source = next((a for a in sys.argv[1:] if not a.startswith('--')), str(ROOT / 'engine.py'))
spec = importlib.util.spec_from_file_location('candidate', source)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
checks = 0

MP4_A = 'data:video/mp4;base64,AAAAIGZ0eXBpc29tAAACAGlzb21pc28yYXZjMW1wNDEAAANibW9vdgAAAGxtdmhkAAAAAAAAAAAAAAAAAAAD6AAAAfQAAQAAAQAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAgAAAox0cmFrAAAAXHRraGQAAAADAAAAAAAAAAAAAAABAAAAAAAAAfQAAAAAAAAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAACAAAAAYAAAAAAAkZWR0cwAAABxlbHN0AAAAAAAAAAEAAAH0AAAQAAABAAAAAAIEbWRpYQAAACBtZGhkAAAAAAAAAAAAAAAAAABAAAAAKABVxAAAAAAALWhkbHIAAAAAAAAAAHZpZGUAAAAAAAAAAAAAAABWaWRlb0hhbmRsZXIAAAABr21pbmYAAAAUdm1oZAAAAAEAAAAAAAAAAAAAACRkaW5mAAAAHGRyZWYAAAAAAAAAAQAAAAx1cmwgAAAAAQAAAW9zdGJsAAAAv3N0c2QAAAAAAAAAAQAAAK9hdmMxAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAAAACAAGABIAAAASAAAAAAAAAABFUxhdmM2Mi4yOC4xMDAgbGlieDI2NAAAAAAAAAAAAAAAGP//AAAANWF2Y0MBZAAK/+EAGGdkAAqs2Ul+XARAAAADAEAAAAQDxIllgAEABmjr48siwP34+AAAAAAQcGFzcAAAAAEAAAABAAAAFGJ0cnQAAAAAAAAvQAAAAAAAAAAYc3R0cwAAAAAAAAABAAAABAAACAAAAAAUc3RzcwAAAAAAAAABAAAAAQAAAChjdHRzAAAAAAAAAAMAAAABAAAQAAAAAAEAACAAAAAAAgAACAAAAAAcc3RzYwAAAAAAAAABAAAAAQAAAAQAAAABAAAAJHN0c3oAAAAAAAAAAAAAAAQAAALPAAAADQAAAAwAAAAMAAAAFHN0Y28AAAAAAAAAAQAAA5IAAABidWR0YQAAAFptZXRhAAAAAAAAACFoZGxyAAAAAAAAAABtZGlyYXBwbAAAAAAAAAAAAAAAAC1pbHN0AAAAJal0b28AAAAdZGF0YQAAAAEAAAAATGF2ZjYyLjEyLjEwMAAAAAhmcmVlAAAC/G1kYXQAAAKtBgX//6ncRem95tlIt5Ys2CDZI+7veDI2NCAtIGNvcmUgMTY1IHIzMjIyIGIzNTYwNWEgLSBILjI2NC9NUEVHLTQgQVZDIGNvZGVjIC0gQ29weWxlZnQgMjAwMy0yMDI1IC0gaHR0cDovL3d3dy52aWRlb2xhbi5vcmcveDI2NC5odG1sIC0gb3B0aW9uczogY2FiYWM9MSByZWY9MyBkZWJsb2NrPTE6MDowIGFuYWx5c2U9MHgzOjB4MTEzIG1lPWhleCBzdWJtZT03IHBzeT0xIHBzeV9yZD0xLjAwOjAuMDAgbWl4ZWRfcmVmPTEgbWVfcmFuZ2U9MTYgY2hyb21hX21lPTEgdHJlbGxpcz0xIDh4OGRjdD0xIGNxbT0wIGRlYWR6b25lPTIxLDExIGZhc3RfcHNraXA9MSBjaHJvbWFfcXBfb2Zmc2V0PS0yIHRocmVhZHM9MSBsb29rYWhlYWRfdGhyZWFkcz0xIHNsaWNlZF90aHJlYWRzPTAgbnI9MCBkZWNpbWF0ZT0xIGludGVybGFjZWQ9MCBibHVyYXlfY29tcGF0PTAgY29uc3RyYWluZWRfaW50cmE9MCBiZnJhbWVzPTMgYl9weXJhbWlkPTIgYl9hZGFwdD0xIGJfYmlhcz0wIGRpcmVjdD0xIHdlaWdodGI9MSBvcGVuX2dvcD0wIHdlaWdodHA9MiBrZXlpbnQ9MjUwIGtleWludF9taW49OCBzY2VuZWN1dD00MCBpbnRyYV9yZWZyZXNoPTAgcmNfbG9va2FoZWFkPTQwIHJjPWNyZiBtYnRyZWU9MSBjcmY9MjMuMCBxY29tcD0wLjYwIHFwbWluPTAgcXBtYXg9NjkgcXBzdGVwPTQgaXBfcmF0aW89MS40MCBhcT0xOjEuMDAAgAAAABpliIQAEP/+5sD5llUNV3/9aT0r+M0i2Ofd3wAAAAlBmiNsQ7/+q4AAAAAIQZ5BeId/RsEAAAAIAZ5iakO/RsA='
MP4_B = 'data:video/mp4;base64,AAAAIGZ0eXBpc29tAAACAGlzb21pc28yYXZjMW1wNDEAAANhbW9vdgAAAGxtdmhkAAAAAAAAAAAAAAAAAAAD6AAAAfQAAQAAAQAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAgAAAot0cmFrAAAAXHRraGQAAAADAAAAAAAAAAAAAAABAAAAAAAAAfQAAAAAAAAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAADAAAAAgAAAAAAAkZWR0cwAAABxlbHN0AAAAAAAAAAEAAAH0AAAQAAABAAAAAAIDbWRpYQAAACBtZGhkAAAAAAAAAAAAAAAAAABAAAAAKABVxAAAAAAALWhkbHIAAAAAAAAAAHZpZGUAAAAAAAAAAAAAAABWaWRlb0hhbmRsZXIAAAABrm1pbmYAAAAUdm1oZAAAAAEAAAAAAAAAAAAAACRkaW5mAAAAHGRyZWYAAAAAAAAAAQAAAAx1cmwgAAAAAQAAAW5zdGJsAAAAvnN0c2QAAAAAAAAAAQAAAK5hdmMxAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAAAADAAIABIAAAASAAAAAAAAAABFUxhdmM2Mi4yOC4xMDAgbGlieDI2NAAAAAAAAAAAAAAAGP//AAAANGF2Y0MBZAAK/+EAF2dkAAqs2U1sBEAAAAMAQAAABAPEiWWAAQAGaOvjyyLA/fj4AAAAABBwYXNwAAAAAQAAAAEAAAAUYnRydAAAAAAAAC9wAAAAAAAAABhzdHRzAAAAAAAAAAEAAAAEAAAIAAAAABRzdHNzAAAAAAAAAAEAAAABAAAAKGN0dHMAAAAAAAAAAwAAAAEAABAAAAAAAQAAIAAAAAACAAAIAAAAABxzdHNjAAAAAAAAAAEAAAABAAAABAAAAAEAAAAkc3RzegAAAAAAAAAAAAAABAAAAtIAAAANAAAADAAAAAwAAAAUc3RjbwAAAAAAAAABAAADkQAAAGJ1ZHRhAAAAWm1ldGEAAAAAAAAAIWhkbHIAAAAAAAAAAG1kaXJhcHBsAAAAAAAAAAAAAAAALWlsc3QAAAAlqXRvbwAAAB1kYXRhAAAAAQAAAABMYXZmNjIuMTIuMTAwAAAACGZyZWUAAAL/bWRhdAAAAq0GBf//qdxF6b3m2Ui3lizYINkj7u94MjY0IC0gY29yZSAxNjUgcjMyMjIgYjM1NjA1YSAtIEguMjY0L01QRUctNCBBVkMgY29kZWMgLSBDb3B5bGVmdCAyMDAzLTIwMjUgLSBodHRwOi8vd3d3LnZpZGVvbGFuLm9yZy94MjY0Lmh0bWwgLSBvcHRpb25zOiBjYWJhYz0xIHJlZj0zIGRlYmxvY2s9MTowOjAgYW5hbHlzZT0weDM6MHgxMTMgbWU9aGV4IHN1Ym1lPTcgcHN5PTEgcHN5X3JkPTEuMDA6MC4wMCBtaXhlZF9yZWY9MSBtZV9yYW5nZT0xNiBjaHJvbWFfbWU9MSB0cmVsbGlzPTEgOHg4ZGN0PTEgY3FtPTAgZGVhZHpvbmU9MjEsMTEgZmFzdF9za2lwPTEgY2hyb21hX3FwX29mZnNldD0tMiB0aHJlYWRzPTEgbG9va2FoZWFkX3RocmVhZHM9MSBzbGljZWRfdGhyZWFkcz0wIG5yPTAgZGVjaW1hdGU9MSBpbnRlcmxhY2VkPTAgYmx1cmF5X2NvbXBhdD0wIGNvbnN0cmFpbmVkX2ludHJhPTAgYmZyYW1lcz0zIGJfcHlyYW1pZD0yIGJfYWRhcHQ9MSBiX2JpYXM9MCBkaXJlY3Q9MSB3ZWlnaHRiPTEgb3Blbl9nb3A9MCB3ZWlnaHRwPTIga2V5aW50PTI1MCBrZXlpbnRfbWluPTggc2NlbmVjdXQ9NDAgaW50cmFfcmVmcmVzaD0wIHJjX2xvb2thaGVhZD00MCByYz1jcmYgbWJ0cmVlPTEgY3JmPTIzLjAgcWNvbXA9MC42MCBxcG1pbj0wIHFwbWF4PTY5IHFwc3RlcD00IGlwX3JhdGlvPTEuNDAgYXE9MToxLjAwAIAAAAAdZYiEABD//ubA+ZZaIeOAUVrhk60i5SXNDxS/T0AAAAJQZojbEO//qqwAAAACEGeQXiHfykhAAAACAGeYmpDvykg'


def ok(cond, label):
    global checks
    assert cond, label
    checks += 1
    print('PASS', label)


def png(w, h, rgb):
    raw = b''.join(b'\x00' + bytes(rgb) * w for _ in range(h))
    def chunk(t, d):
        return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xffffffff)
    import base64
    data = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)) + \
        chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b'')
    return 'data:image/png;base64,' + base64.b64encode(data).decode()


POSTER = png(40, 60, (10, 160, 90))


def page_js(kind='video'):
    """kind: video -> viewer with real <video>; none -> click does nothing; empty -> viewer without video."""
    return '''document.body.innerHTML = `
      <div data-testid="hatch-chat-attachment-presentation-video">
        <div id="wrap" role="button" data-hatch-video-wrapper="true"
             data-hatch-video-poster="__POSTER__" aria-label="Open animated video snow.mp4">
          <img src="__POSTER__">
        </div>
      </div>
      <video data-hatch-media-owner="avatar-layer" src="__AVATAR__" preload="none"></video>`;
      window.clicks = 0; window.viewerClosed = 0;
      document.getElementById('wrap').addEventListener('click', function(){
        window.clicks++;
        var kind = __KIND__;
        if(kind === 'none') return;
        setTimeout(function(){
          var d = document.createElement('div');
          d.setAttribute('role', 'dialog'); d.id = 'viewer';
          if(kind === 'video'){
            var v = document.createElement('video');
            v.setAttribute('poster', '__POSTER__');
            v.src = __VIDEO__; v.preload = 'auto'; v.muted = true;
            v.play && v.play().catch(function(){});
            d.appendChild(v);
          }
          document.body.appendChild(d);
        }, 300);
      });
      document.addEventListener('keydown', function(e){
        if(e.key !== 'Escape') return;
        var d = document.getElementById('viewer');
        if(d){ d.remove(); window.viewerClosed++; }
      });'''.replace('__POSTER__', POSTER).replace('__AVATAR__', MP4_B) \
        .replace('__VIDEO__', json.dumps(MP4_A)).replace('__KIND__', json.dumps(kind))


with tempfile.TemporaryDirectory(prefix='muse-video-test-', dir=Path.home(), ignore_cleanup_errors=True) as tmp:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    chromium = os.environ.get('MUSE2API_CHROMIUM') or next(
        (shutil.which(n) for n in ('chromium', 'chromium-browser', 'google-chrome') if shutil.which(n)), None)
    if not chromium:
        raise SystemExit('Chromium required; set MUSE2API_CHROMIUM to its executable.')
    cfg = SimpleNamespace(chromium=chromium, cdp_port=port, home_dir=str(Path.home()), extra_path='',
                          profile_dir=tmp + '/profile', data_dir=tmp, download_dir=tmp + '/downloads',
                          media_dir=tmp + '/media')
    Path(cfg.download_dir).mkdir()
    engine = module.MuseEngine(cfg)
    try:
        engine.start()
        page = engine._open_page()
        engine.page = page
        engine._scroll_bottom = lambda: None

        # 1. the poster-only card is recognised from videoWrapper without a <video>
        page.js(page_js('video'))
        time.sleep(0.3)
        att = engine.attachments()[-1]
        ok(att['src'] == POSTER and att['vName'].lower().endswith('.mp4')
           and att['videoWrapper'] is True and att['hasVideo'] is False,
           'poster-only card exposes vName and videoWrapper')
        matched = engine._wait_attachment('', 3, 'video')
        ok(matched and matched['src'] == POSTER, 'the lazy card is matched as a video result')

        # 2. opening the card yields the real viewer <video>; bytes are the mp4, not the poster
        viewed = engine._open_video_viewer(att, timeout=8)
        ok(viewed and (viewed['w'], viewed['h']) == (32, 24), 'the viewer video is found (%s)' % (viewed,))
        data, mime, _ = engine.extract_bytes(viewed['src'], expect='video')
        ok(data[4:8] == b'ftyp' and module._sniff_mime(data) == 'video/mp4', 'the viewer video bytes are read')
        engine._close_viewer()
        ok(page.js("!!document.getElementById('viewer')") is False and page.js('window.viewerClosed') == 1,
           'the viewer is closed again')

        # 3. a poster card with neither vName nor videoWrapper is still rejected
        page.js('''document.body.innerHTML='<div data-testid="hatch-chat-attachment-presentation-video">'
          + '<img src="%s"></div>';''' % POSTER)
        time.sleep(0.3)
        ok(engine._wait_attachment('', 2, 'video') is None, 'a bare cover image is not accepted as a video')

        # 4. whole lazy flow: the task saves the viewer's mp4
        page.js('document.body.innerHTML="";')
        engine._agent_count = lambda: 0

        def fake_send(prompt):
            page.js(page_js('video'))
            return 'clicked'
        engine._send = fake_send
        res = engine._generate_attached('snow', 'video', time.monotonic() + 30, None, None, set())
        saved = open(res['path'], 'rb').read()
        ok(res['ext'] == '.mp4' and saved[4:8] == b'ftyp' and (res['w'], res['h']) == (32, 24),
           'a lazy video task delivers the mp4 from the viewer')

        # 5. byte extraction can fail while the video is still encoding: retry the viewer, never fall back to poster
        real_extract = engine.extract_bytes
        calls = {'n': 0}

        def flaky_extract(src, expect='image', retries=4):
            calls['n'] += 1
            if calls['n'] == 1:
                raise module.MuseGenerationError('transient')
            return real_extract(src, expect=expect)

        def no_fallback(src, timeout=180):
            raise AssertionError('must not fall back to the poster/download path')
        engine.extract_bytes = flaky_extract
        engine._download_fallback = no_fallback
        page.js('document.body.innerHTML="";')
        res = engine._generate_attached('snow', 'video', time.monotonic() + 30, None, None, set())
        ok(calls['n'] >= 2 and open(res['path'], 'rb').read()[4:8] == b'ftyp',
           'a failed viewer extraction is retried instead of falling back')
        engine.extract_bytes = real_extract

        # 6. inline <video> results still work without opening any viewer
        def fake_inline(prompt):
            page.js('document.body.innerHTML=`<div data-testid="hatch-chat-attachment-presentation-video">'
                    '<video src="' + MP4_B + '" preload="auto" muted></video></div>`;window.clicks = 0;')
            return 'clicked'
        engine._send = fake_inline
        page.js('document.body.innerHTML="";')
        res = engine._generate_attached('snow', 'video', time.monotonic() + 30, None, None, set())
        ok(res['ext'] == '.mp4' and page.js('window.clicks') == 0, 'an inline video result needs no viewer')

        # 7. a viewer that never gets a video is a clear failure, not a poster
        def fake_empty(prompt):
            page.js(page_js('empty'))
            return 'clicked'
        engine._send = fake_empty
        page.js('document.body.innerHTML="";')
        try:
            engine._generate_attached('snow', 'video', time.monotonic() + 5, None, None, set())
            ok(False, 'an empty viewer must fail')
        except module.MuseGenerationError as exc:
            ok('视频结果卡' in str(exc), 'an empty viewer fails without delivering the poster')
    finally:
        try:
            engine.stop()
        except Exception:
            pass
print('VIDEO_LAZY_CARD %d passed' % checks)
