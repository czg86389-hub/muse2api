"""Per-account persistent browser fingerprint isolation (no network).

Run: PYTHONPATH=. python tests/test_fingerprint.py
Set MUSE2API_FP_BROWSER=1 to additionally verify overrides in a real headless Chrome.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import fingerprint as fp  # noqa: E402

CHROME = "157.0.8103.78"
ACCOUNTS = [f"acc{i:03d}" for i in range(40)]


def consistent(tc, p):
    os_key = p["os"]
    info = fp._OS_INFO[os_key]
    tc.assertEqual(p["platform"], info["navigator_platform"])
    tc.assertEqual(p["user_agent"], fp.build_user_agent(os_key, p["chrome_version"]))
    tc.assertIn(info["ua_os"], p["user_agent"])
    tc.assertNotIn("Headless", p["user_agent"])
    md = p["user_agent_metadata"]
    tc.assertEqual(md["platform"], info["ch_platform"])
    tc.assertFalse(md["mobile"])
    major = p["chrome_version"].split(".")[0]
    tc.assertIn(f"Chrome/{major}.0.0.0", p["user_agent"])
    tc.assertEqual(md["fullVersion"], p["chrome_version"])
    tc.assertIn({"brand": "Google Chrome", "version": major}, md["brands"])
    tc.assertIn({"brand": "Google Chrome", "version": p["chrome_version"]}, md["fullVersionList"])
    tc.assertIn((p["webgl_vendor"], p["webgl_renderer"]), info["webgl"])
    if os_key == "windows":
        tc.assertIn("Direct3D11", p["webgl_renderer"])
    elif os_key == "macos":
        tc.assertIn("Metal", p["webgl_renderer"])
        tc.assertEqual(p["device_scale_factor"], 2)
    else:
        tc.assertTrue("OpenGL" in p["webgl_renderer"] or "Mesa" in p["webgl_renderer"])
    tc.assertEqual(p["languages"][0], p["locale"])
    tc.assertTrue(p["accept_language"].startswith(p["locale"]))
    tc.assertIn((p["locale"], p["languages"], p["timezone"]), fp._LOCALE_CHOICES)
    tc.assertLessEqual(p["viewport"]["width"], p["screen"]["width"])
    tc.assertLessEqual(p["viewport"]["height"], p["screen"]["avail_height"])
    tc.assertGreaterEqual(p["viewport"]["height"], 720)
    metrics = fp.automation_metrics(p)
    tc.assertGreaterEqual(metrics["width"], fp.AUTOMATION_MIN_WIDTH)
    tc.assertGreaterEqual(metrics["height"], fp.AUTOMATION_MIN_HEIGHT)
    tc.assertGreaterEqual(metrics["screenWidth"], metrics["width"])
    tc.assertGreaterEqual(metrics["screenHeight"], metrics["height"])
    if os_key == "macos" and "Intel" in p["webgl_renderer"]:
        tc.assertEqual(md["architecture"], "x86")
    elif os_key == "macos":
        tc.assertEqual(md["architecture"], "arm")
    else:
        tc.assertEqual(md["architecture"], info["architecture"])
    tc.assertIn(p["device_memory"], (0.25, 0.5, 1, 2, 4, 8))
    tc.assertEqual(p["max_touch_points"], 0)
    tc.assertIsInstance(p["noise_seed"], int)
    tc.assertGreater(p["noise_seed"], 0)


class ProfileTests(unittest.TestCase):
    def test_generation_is_deterministic_and_consistent(self):
        seen_os = set()
        for acc in ACCOUNTS:
            a = fp.generate_profile(acc, CHROME)
            b = fp.generate_profile(acc, CHROME)
            a.pop("created_at"), b.pop("created_at")
            self.assertEqual(a, b, acc)
            consistent(self, a)
            seen_os.add(a["os"])
        self.assertGreaterEqual(len(seen_os), 2, seen_os)

    def test_accounts_get_distinct_fingerprints(self):
        profiles = [fp.generate_profile(a, CHROME) for a in ACCOUNTS]
        seeds = [p["noise_seed"] for p in profiles]
        self.assertEqual(len(set(seeds)), len(seeds))
        signatures = {fp.profile_signature(p) for p in profiles}
        self.assertEqual(len(signatures), len(profiles))
        # 可见维度组合也应有足够多样性
        visible = {(p["user_agent"], p["screen"]["width"], p["timezone"], p["webgl_renderer"],
                    p["hardware_concurrency"]) for p in profiles}
        self.assertGreater(len(visible), len(profiles) // 2)

    def test_chrome_version_follows_installed_binary(self):
        p = fp.generate_profile("x", "150.0.7000.1")
        self.assertIn("Chrome/150.0.0.0", p["user_agent"])
        self.assertEqual(p["user_agent_metadata"]["fullVersion"], "150.0.7000.1")
        self.assertEqual(fp.parse_chrome_version("Chromium 151.0.1.2 snap"), "151.0.1.2")
        self.assertIsNone(fp.parse_chrome_version("nope"))
        self.assertEqual(fp.detect_chrome_version("/nonexistent/chrome-binary"), fp.DEFAULT_CHROME_VERSION)


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="muse-fp-")
        self.path = os.path.join(self.tmp, "data", fp.STORE_FILENAME)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_persist_and_reload_across_instances(self):
        first = {a: fp.FingerprintStore(self.path).get_or_create(a, CHROME) for a in ACCOUNTS[:10]}
        self.assertTrue(os.path.exists(self.path))
        data = json.loads(Path(self.path).read_text())
        self.assertEqual(set(data["profiles"]), set(ACCOUNTS[:10]))
        reloaded = fp.FingerprintStore(self.path)
        for a, p in first.items():
            self.assertEqual(reloaded.get_or_create(a, CHROME), p)
        sigs = [fp.profile_signature(p) for p in first.values()]
        self.assertEqual(len(set(sigs)), len(sigs))

    def test_stored_profile_is_kept_even_if_generation_would_differ(self):
        store = fp.FingerprintStore(self.path)
        p = store.get_or_create("keep", CHROME)
        data = json.loads(Path(self.path).read_text())
        data["profiles"]["keep"]["timezone"] = "Pacific/Auckland"
        Path(self.path).write_text(json.dumps(data))
        self.assertEqual(fp.FingerprintStore(self.path).get_or_create("keep", CHROME)["timezone"],
                         "Pacific/Auckland")
        self.assertNotEqual(p["timezone"], "Pacific/Auckland") if p["timezone"] != "Pacific/Auckland" else None

    def test_chrome_upgrade_only_updates_version_fields(self):
        p = fp.FingerprintStore(self.path).get_or_create("up", CHROME)
        q = fp.FingerprintStore(self.path).get_or_create("up", "158.0.8200.10")
        self.assertEqual(q["chrome_version"], "158.0.8200.10")
        self.assertIn("Chrome/158.0.0.0", q["user_agent"])
        for k in ("noise_seed", "os", "timezone", "screen", "webgl_renderer", "languages"):
            self.assertEqual(p[k], q[k], k)

    def test_collision_is_resolved_with_salt(self):
        store = fp.FingerprintStore(self.path)
        store.get_or_create("one", CHROME)
        # 伪造：让已存账号 one 的签名恰好等于 two 将生成的默认签名
        data = json.loads(Path(self.path).read_text())
        forced = fp.generate_profile("two", CHROME)
        data["profiles"]["one"] = forced
        Path(self.path).write_text(json.dumps(data))
        two = fp.FingerprintStore(self.path).get_or_create("two", CHROME)
        self.assertNotEqual(fp.profile_signature(two), fp.profile_signature(forced))
        self.assertEqual(two["account_id"], "two")
        self.assertGreaterEqual(two["salt"], 1)

    def test_corrupt_file_is_regenerated_deterministically(self):
        os.makedirs(os.path.dirname(self.path))
        Path(self.path).write_text("{not json")
        p = fp.FingerprintStore(self.path).get_or_create("c", CHROME)
        q = fp.generate_profile("c", CHROME)
        self.assertEqual(p["noise_seed"], q["noise_seed"])

    def test_concurrent_creation_keeps_all_accounts(self):
        def work(a):
            fp.FingerprintStore(self.path).get_or_create(a, CHROME)
        threads = [threading.Thread(target=work, args=(a,)) for a in ACCOUNTS]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        data = json.loads(Path(self.path).read_text())
        self.assertEqual(set(data["profiles"]), set(ACCOUNTS))
        self.assertFalse([n for n in os.listdir(os.path.dirname(self.path)) if n.endswith(".tmp")])

    def test_get_profile_uses_cfg_data_dir_and_memory_without_it(self):
        cfg = SimpleNamespace(data_dir=os.path.join(self.tmp, "data"), chromium=None)
        with patch.object(fp, "detect_chrome_version", return_value=CHROME):
            p = fp.get_profile(cfg, "acc-cfg")
            self.assertEqual(fp.get_profile(SimpleNamespace(data_dir=cfg.data_dir), "acc-cfg"), p)
        self.assertTrue(os.path.exists(self.path))
        self.assertIsNone(fp.store_path_for(SimpleNamespace()))
        with patch.object(fp, "detect_chrome_version", return_value=CHROME):
            m = fp.get_profile(SimpleNamespace(), None)
        self.assertEqual(m["account_id"], fp.FALLBACK_ACCOUNT_KEY)

    def test_remove(self):
        store = fp.FingerprintStore(self.path)
        store.get_or_create("gone", CHROME)
        self.assertTrue(store.remove("gone"))
        self.assertFalse(store.remove("gone"))


class LaunchArgTests(unittest.TestCase):
    base = ["chrome", "--headless=new", "--no-sandbox", "--window-size=1440,2400",
            "--remote-debugging-port=1", "--user-data-dir=/x", "about:blank"]

    def test_adds_stealth_flag_before_url_and_keeps_existing(self):
        out = fp.merge_launch_args(self.base)
        self.assertIn("--disable-blink-features=AutomationControlled", out)
        self.assertLess(out.index("--disable-blink-features=AutomationControlled"), out.index("about:blank"))
        for a in self.base:
            self.assertIn(a, out)
        self.assertEqual(len(out), len(self.base) + 1)
        self.assertEqual(fp.merge_launch_args(out), out)  # 幂等
        # 不引入进程级 UA/lang，避免所有账号共用同一指纹
        self.assertFalse(any(a.startswith(("--user-agent", "--lang")) for a in out))

    def test_merges_existing_disable_blink_features(self):
        out = fp.merge_launch_args(["chrome", "--disable-blink-features=Foo", "about:blank"])
        self.assertIn("--disable-blink-features=Foo,AutomationControlled", out)
        self.assertEqual(sum(a.startswith("--disable-blink-features") for a in out), 1)

    def test_profile_launch_args(self):
        p = fp.generate_profile("a", CHROME)
        args = fp.profile_launch_args(p)
        self.assertIn(f"--user-agent={p['user_agent']}", args)
        self.assertIn(f"--lang={p['locale']}", args)
        self.assertIn("--disable-blink-features=AutomationControlled", args)


class CDPPayloadTests(unittest.TestCase):
    def test_commands(self):
        p = fp.generate_profile("cdp", CHROME)
        cmds = dict(fp.cdp_commands(p))
        self.assertEqual([m for m, _ in fp.cdp_commands(p)], [
            "Emulation.setUserAgentOverride", "Emulation.setDeviceMetricsOverride",
            "Emulation.setTimezoneOverride", "Emulation.setLocaleOverride",
            "Page.addScriptToEvaluateOnNewDocument"])
        ua = cmds["Emulation.setUserAgentOverride"]
        self.assertEqual(ua["userAgent"], p["user_agent"])
        self.assertEqual(ua["platform"], p["platform"])
        self.assertEqual(ua["userAgentMetadata"], p["user_agent_metadata"])
        self.assertEqual(ua["acceptLanguage"], p["accept_language"])
        dm = cmds["Emulation.setDeviceMetricsOverride"]
        metrics = fp.automation_metrics(p)
        self.assertEqual((dm["width"], dm["height"]), (metrics["width"], metrics["height"]))
        self.assertGreaterEqual(dm["width"], 1440)
        self.assertGreaterEqual(dm["height"], 2400)
        self.assertEqual(dm["deviceScaleFactor"], p["device_scale_factor"])
        self.assertEqual((dm["screenWidth"], dm["screenHeight"]), (metrics["screenWidth"], metrics["screenHeight"]))
        self.assertFalse(dm["mobile"])
        self.assertEqual(cmds["Emulation.setTimezoneOverride"], {"timezoneId": p["timezone"]})
        self.assertEqual(cmds["Emulation.setLocaleOverride"], {"locale": p["locale"]})
        json.dumps(fp.cdp_commands(p))  # 可序列化

    def test_script_contents_and_syntax(self):
        node = shutil.which("node")
        scripts = {}
        for a in ACCOUNTS[:12]:
            p = fp.generate_profile(a, CHROME)
            s = fp.build_stealth_script(p)
            scripts[a] = s
            for needle in ("webdriver", "cdc_", "window.chrome", "navigator.plugins", "mimeTypes",
                           "notifications", "hardwareConcurrency", "deviceMemory", "'platform'",
                           "maxTouchPoints", "'languages'", "availHeight", "outerWidth", "outerHeight",
                           "toDataURL", "toBlob", "getImageData", "0x9245", "0x9246",
                           "Function.prototype.toString", "__muse2apiFp", "return false"):
                self.assertIn(needle, s, needle)
            self.assertNotIn("CanvasRenderingContext2D.prototype, 'getImageData'", s)
            self.assertNotIn("'readPixels'", s)
            self.assertNotIn("getChannelData", s)
            self.assertIn(json.dumps(p["webgl_renderer"]), s)
            self.assertIn(f'"noise_seed": {p["noise_seed"]}', s)
            self.assertNotIn("__FP_JSON__", s)
            if node:
                with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
                    f.write(s)
                try:
                    r = subprocess.run([node, "--check", f.name], capture_output=True, text=True)
                    self.assertEqual(r.returncode, 0, r.stderr)
                finally:
                    os.unlink(f.name)
        self.assertEqual(len(set(scripts.values())), len(scripts))

    def test_script_payload_cannot_break_out(self):
        p = fp.generate_profile("esc", CHROME)
        p["webgl_renderer"] = "</script><script>alert(1)</script>"
        s = fp.build_stealth_script(p)
        self.assertNotIn("</script>", s)

    def test_apply_to_page_tolerates_single_failure(self):
        calls = []

        class Page:
            def send(self, method, params=None):
                calls.append(method)
                if method == "Emulation.setLocaleOverride":
                    raise RuntimeError("unsupported")
                return {}
        failed = fp.apply_to_page(Page(), fp.generate_profile("f", CHROME))
        self.assertEqual(failed, ["Emulation.setLocaleOverride"])
        self.assertEqual(len(calls), 5)


class EngineHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="muse-fp-engine-")
        os.environ.pop("MUSE2API_FINGERPRINT", None)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("MUSE2API_FINGERPRINT", None)

    def _engine(self):
        from engine import MuseEngine
        cfg = SimpleNamespace(profile_dir=self.tmp, data_dir=os.path.join(self.tmp, "data"),
                              download_dir=os.path.join(self.tmp, "dl"), cdp_port=1, login_wait=5,
                              chromium="chrome", home_dir=self.tmp, extra_path="")
        return MuseEngine(cfg)

    def _ensure(self, eng, account_id, proxy=None):
        order = []

        class Page:
            def send(self, method, params=None):
                order.append((method, params))
                return {}
            def js(self, *_):
                return True
            def close(self):
                pass
        page = Page()
        eng.proxy_resolver = (lambda _a: proxy) if proxy else None
        with patch.object(eng, "renew_session_http", return_value={}), \
                patch.object(eng, "_open_page", return_value=page) as opened, \
                patch.object(eng, "_apply_cookies", side_effect=lambda *a, **k: order.append(("cookies", None))), \
                patch.object(eng, "_wait_ws_ready", return_value=True):
            eng.ensure_page({"hatch_sess": "s"}, {}, account_id=account_id)
        return order, opened

    def test_overrides_applied_before_navigation_per_account(self):
        eng = self._engine()
        order, opened = self._ensure(eng, "acct-A", proxy={"server": "http://127.0.0.1:9"})
        methods = [m for m, _ in order]
        opened.assert_called_once_with(proxy={"server": "http://127.0.0.1:9"})
        nav = methods.index("Page.navigate")
        for m in ("Emulation.setUserAgentOverride", "Emulation.setDeviceMetricsOverride",
                  "Emulation.setTimezoneOverride", "Emulation.setLocaleOverride",
                  "Page.addScriptToEvaluateOnNewDocument"):
            self.assertIn(m, methods[:nav])
        self.assertLess(methods.index("Page.addScriptToEvaluateOnNewDocument"), methods.index("cookies"))
        stored = json.loads(Path(eng.cfg.data_dir, fp.STORE_FILENAME).read_text())["profiles"]
        self.assertIn("acct-A", stored)
        ua_a = next(p for m, p in order if m == "Emulation.setUserAgentOverride")

        eng2 = self._engine()  # 模拟重启
        order2, _ = self._ensure(eng2, "acct-A")
        ua_a2 = next(p for m, p in order2 if m == "Emulation.setUserAgentOverride")
        self.assertEqual(ua_a, ua_a2)
        order3, _ = self._ensure(self._engine(), "acct-B")
        src_a = next(p for m, p in order if m == "Page.addScriptToEvaluateOnNewDocument")["source"]
        src_b = next(p for m, p in order3 if m == "Page.addScriptToEvaluateOnNewDocument")["source"]
        self.assertNotEqual(src_a, src_b)

    def test_toggle_disables_fingerprint(self):
        os.environ["MUSE2API_FINGERPRINT"] = "0"
        self.assertFalse(fp.fingerprint_enabled())
        order, _ = self._ensure(self._engine(), "acct-off")
        self.assertFalse(any(m.startswith("Emulation.") or m == "Page.addScriptToEvaluateOnNewDocument"
                             for m, _ in order))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "data", fp.STORE_FILENAME)))
        os.environ["MUSE2API_FINGERPRINT"] = "1"
        self.assertTrue(fp.fingerprint_enabled())
        self.assertTrue(fp.fingerprint_enabled(SimpleNamespace()))
        self.assertFalse(fp.fingerprint_enabled(SimpleNamespace(fingerprint_enabled=False)))

    def test_fingerprint_failure_does_not_break_page(self):
        eng = self._engine()
        with patch.object(fp, "get_profile", side_effect=OSError("disk")):
            order, _ = self._ensure(eng, "acct-err")
        self.assertIn("Page.navigate", [m for m, _ in order])

    def test_apply_to_page_exception_does_not_break_page_or_proxy(self):
        eng = self._engine()
        proxy = {"server": "http://127.0.0.1:9"}
        with patch.object(fp, "apply_to_page", side_effect=RuntimeError("cdp boom")):
            order, opened = self._ensure(eng, "acct-apply-err", proxy=proxy)
        opened.assert_called_once_with(proxy=proxy)
        methods = [m for m, _ in order]
        self.assertIn("cookies", methods)
        self.assertIn("Page.navigate", methods)
        self.assertEqual(eng._ensure_local().proxy_config, proxy)

    def test_launch_args_include_stealth_flag(self):
        from engine import MuseEngine
        captured = {}

        class Proc:
            def poll(self):
                return None
        eng = self._engine()

        def fake_popen(args, **kwargs):
            captured["args"] = args
            return Proc()
        with patch("engine.http_json", side_effect=[Exception("none"), {"webSocketDebuggerUrl": "ws://x"}]), \
                patch("engine.subprocess.Popen", side_effect=fake_popen), \
                patch("engine.CDP", return_value=SimpleNamespace()), \
                patch("engine.time.sleep"):
            eng.start()
        self.assertIn("--disable-blink-features=AutomationControlled", captured["args"])
        self.assertIn("--window-size=1440,2400", captured["args"])
        self.assertEqual(captured["args"][-1], "about:blank")
        self.assertIsInstance(eng, MuseEngine)


class RobustnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="muse-fp-robust-")
        self.path = os.path.join(self.tmp, "data", fp.STORE_FILENAME)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_missing_directory_is_created(self):
        self.assertFalse(os.path.exists(os.path.dirname(self.path)))
        p = fp.FingerprintStore(self.path).get_or_create("dir", CHROME)
        self.assertTrue(os.path.isfile(self.path))
        self.assertEqual(p["account_id"], "dir")
        mode = os.stat(self.path).st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_empty_file_is_quarantined_and_regenerated(self):
        os.makedirs(os.path.dirname(self.path))
        Path(self.path).write_text("")
        p = fp.FingerprintStore(self.path).get_or_create("empty", CHROME)
        self.assertEqual(p["noise_seed"], fp.generate_profile("empty", CHROME)["noise_seed"])
        backups = [n for n in os.listdir(os.path.dirname(self.path)) if ".corrupt." in n]
        self.assertTrue(backups)

    def test_corrupt_file_is_quarantined(self):
        os.makedirs(os.path.dirname(self.path))
        Path(self.path).write_text("{not json")
        fp.FingerprintStore(self.path).get_or_create("c2", CHROME)
        backups = [n for n in os.listdir(os.path.dirname(self.path)) if n.startswith(fp.STORE_FILENAME + ".corrupt.")]
        self.assertTrue(backups)
        self.assertEqual(Path(os.path.join(os.path.dirname(self.path), backups[0])).read_text(), "{not json")

    def test_invalid_nested_profile_is_regenerated(self):
        store = fp.FingerprintStore(self.path)
        store.get_or_create("bad", CHROME)
        data = json.loads(Path(self.path).read_text())
        data["profiles"]["bad"]["viewport"] = None
        Path(self.path).write_text(json.dumps(data))
        p = fp.FingerprintStore(self.path).get_or_create("bad", CHROME)
        self.assertTrue(fp._valid(p))
        self.assertIsInstance(p["viewport"], dict)

    def test_store_path_as_directory_does_not_crash_get_profile(self):
        os.makedirs(self.path)
        cfg = SimpleNamespace(data_dir=os.path.dirname(self.path), chromium=None)
        with patch.object(fp, "detect_chrome_version", return_value=CHROME):
            p = fp.get_profile(cfg, "dir-store")
        self.assertEqual(p["account_id"], "dir-store")

    def test_invalid_profile_does_not_raise_from_apply(self):
        class Page:
            def send(self, method, params=None):
                raise AssertionError("should not send")
        failed = fp.apply_to_page(Page(), {"viewport": None})
        self.assertEqual(failed, ["cdp_commands"])

    def test_apply_to_page_never_raises_when_all_cdp_fail(self):
        class Page:
            def send(self, method, params=None):
                raise RuntimeError("nope")
        failed = fp.apply_to_page(Page(), fp.generate_profile("all-fail", CHROME))
        self.assertEqual(len(failed), 5)

    def test_ua_override_falls_back_without_metadata(self):
        calls = []

        class Page:
            def send(self, method, params=None):
                calls.append((method, params))
                if method == "Emulation.setUserAgentOverride" and "userAgentMetadata" in (params or {}):
                    raise RuntimeError("unknown field")
                return {}
        failed = fp.apply_to_page(Page(), fp.generate_profile("ua-fb", CHROME))
        self.assertEqual(failed, [])
        ua_calls = [p for m, p in calls if m == "Emulation.setUserAgentOverride"]
        self.assertGreaterEqual(len(ua_calls), 2)
        self.assertNotIn("userAgentMetadata", ua_calls[-1])

    def test_device_metrics_fall_back_without_screen_fields(self):
        calls = []

        class Page:
            def send(self, method, params=None):
                calls.append((method, params or {}))
                if method == "Emulation.setDeviceMetricsOverride" and "screenWidth" in (params or {}):
                    raise RuntimeError("old chrome")
                return {}
        failed = fp.apply_to_page(Page(), fp.generate_profile("dm-fb", CHROME))
        self.assertEqual(failed, [])
        dm = [p for m, p in calls if m == "Emulation.setDeviceMetricsOverride"][-1]
        self.assertNotIn("screenWidth", dm)
        self.assertGreaterEqual(dm["height"], 2400)

    def test_automation_viewport_never_below_engine_window(self):
        for acc in ACCOUNTS:
            m = fp.automation_metrics(fp.generate_profile(acc, CHROME))
            self.assertGreaterEqual(m["width"], 1440, acc)
            self.assertGreaterEqual(m["height"], 2400, acc)
            self.assertGreaterEqual(m["screenHeight"], m["height"], acc)

    def test_js_payload_uses_applied_screen(self):
        p = fp.generate_profile("scr", CHROME)
        s = fp.build_stealth_script(p)
        applied = fp.applied_screen(p)
        self.assertIn(f'"height": {applied["height"]}', s)
        self.assertGreaterEqual(applied["height"], 2400)

    def test_multiprocess_writes_do_not_drop_accounts(self):
        import multiprocessing
        ctx = multiprocessing.get_context("fork")
        procs = [ctx.Process(target=_mp_create, args=(self.path, a)) for a in ACCOUNTS[:12]]
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(10)
            self.assertEqual(proc.exitcode, 0)
        data = json.loads(Path(self.path).read_text())
        self.assertEqual(set(data["profiles"]), set(ACCOUNTS[:12]))


def _mp_create(path, account):
    fp.FingerprintStore(path).get_or_create(account, CHROME)


class GeoTimezoneTests(unittest.TestCase):
    """按代理出口 IP 对齐指纹时区：解析、缓存、失效、失败回退、开关、凭据不落盘。"""

    PROXY = {"server": "http://proxy.example.test:2222", "username": "geo-user-xyz", "password": "geo-pass-SECRET"}
    PROXY2 = {"server": "http://other.example.test:3333", "username": "geo-user-xyz", "password": "geo-pass-SECRET"}

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="muse-fp-geo-")
        self.cfg = SimpleNamespace(data_dir=self.tmp, chromium=None)
        self.path = os.path.join(self.tmp, fp.STORE_FILENAME)
        self._env = {k: os.environ.get(k) for k in ("MUSE2API_FINGERPRINT_GEO_TZ", "MUSE2API_FINGERPRINT_GEO_TTL")}
        for k in self._env:
            os.environ.pop(k, None)
        fp._GEO_FAIL_CACHE.clear()
        self.base = fp.FingerprintStore(self.path).get_or_create("geo-acc", CHROME)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        fp._GEO_FAIL_CACHE.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _stored(self):
        return json.loads(Path(self.path).read_text())["profiles"]["geo-acc"]

    def test_resolve_and_override_to_tokyo(self):
        calls = []

        def fake(url, proxy, timeout):
            calls.append((url, proxy is self.PROXY))
            return {"success": True, "ip": "203.0.113.9", "country_code": "JP",
                    "timezone": {"id": "Asia/Tokyo", "abbr": "JST"}}
        with patch.object(fp, "_geo_fetch_json", side_effect=fake):
            p = fp.get_profile(self.cfg, "geo-acc", proxy=self.PROXY)
        self.assertEqual(p["timezone"], "Asia/Tokyo")
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][0].startswith("https://ipwho.is/"))
        self.assertTrue(calls[0][1], "lookup must go through the account proxy")
        st = self._stored()
        self.assertEqual(st["timezone"], "Asia/Tokyo")
        self.assertEqual(st["geo_timezone"], "Asia/Tokyo")
        self.assertEqual(st["geo_country"], "JP")
        self.assertEqual(st["geo_proxy_hash"], fp.proxy_geo_hash(self.PROXY))
        self.assertIsInstance(st["geo_checked_at"], int)
        # 其它指纹维度保持不变
        for k in ("user_agent", "locale", "screen", "noise_seed", "webgl_renderer"):
            self.assertEqual(st[k], self.base[k])

    def test_fallback_endpoint_ip_api(self):
        def fake(url, proxy, timeout):
            if "ipwho" in url:
                raise TimeoutError("slow")
            return {"status": "success", "query": "203.0.113.9", "countryCode": "JP", "timezone": "Asia/Tokyo"}
        with patch.object(fp, "_geo_fetch_json", side_effect=fake):
            self.assertEqual(fp.resolve_proxy_timezone(self.PROXY), ("Asia/Tokyo", "JP"))

    def test_cache_hit_makes_no_network_request(self):
        with patch.object(fp, "_geo_fetch_json", return_value={"timezone": "Asia/Tokyo", "country_code": "JP"}) as m:
            fp.get_profile(self.cfg, "geo-acc", proxy=self.PROXY)
            self.assertEqual(m.call_count, 1)
        with patch.object(fp, "_geo_fetch_json", side_effect=AssertionError("network")) as m:
            for _ in range(3):
                p = fp.get_profile(self.cfg, "geo-acc", proxy=self.PROXY)
                self.assertEqual(p["timezone"], "Asia/Tokyo")
            self.assertEqual(m.call_count, 0)
        # 同一代理换了密码不影响缓存键（键只含 server+用户名）
        with patch.object(fp, "_geo_fetch_json", side_effect=AssertionError("network")):
            p = fp.get_profile(self.cfg, "geo-acc", proxy={**self.PROXY, "password": "rotated"})
            self.assertEqual(p["timezone"], "Asia/Tokyo")

    def test_cache_invalidated_when_proxy_changes(self):
        with patch.object(fp, "_geo_fetch_json", return_value={"timezone": "Asia/Tokyo", "country_code": "JP"}):
            fp.get_profile(self.cfg, "geo-acc", proxy=self.PROXY)
        with patch.object(fp, "_geo_fetch_json", return_value={"timezone": "Europe/Berlin", "country_code": "DE"}) as m:
            p = fp.get_profile(self.cfg, "geo-acc", proxy=self.PROXY2)
            self.assertEqual(m.call_count, 1)
        self.assertEqual(p["timezone"], "Europe/Berlin")
        self.assertEqual(self._stored()["geo_proxy_hash"], fp.proxy_geo_hash(self.PROXY2))
        # 同一 server 换用户名也视为代理变更
        with patch.object(fp, "_geo_fetch_json", return_value={"timezone": "Asia/Tokyo", "country_code": "JP"}) as m:
            p = fp.get_profile(self.cfg, "geo-acc", proxy={**self.PROXY2, "username": "another"})
            self.assertEqual(m.call_count, 1)
        self.assertEqual(p["timezone"], "Asia/Tokyo")

    def test_cache_invalidated_when_ttl_expires(self):
        with patch.object(fp, "_geo_fetch_json", return_value={"timezone": "Asia/Tokyo", "country_code": "JP"}):
            fp.get_profile(self.cfg, "geo-acc", proxy=self.PROXY)
        data = json.loads(Path(self.path).read_text())
        data["profiles"]["geo-acc"]["geo_checked_at"] = int(time.time()) - 90000
        Path(self.path).write_text(json.dumps(data))
        with patch.object(fp, "_geo_fetch_json", return_value={"timezone": "Asia/Tokyo", "country_code": "JP"}) as m:
            p = fp.get_profile(self.cfg, "geo-acc", proxy=self.PROXY)
            self.assertEqual(m.call_count, 1)
        self.assertEqual(p["timezone"], "Asia/Tokyo")
        self.assertGreater(self._stored()["geo_checked_at"], time.time() - 60)
        # 自定义 TTL
        os.environ["MUSE2API_FINGERPRINT_GEO_TTL"] = "10"
        data = json.loads(Path(self.path).read_text())
        data["profiles"]["geo-acc"]["geo_checked_at"] = int(time.time()) - 20
        Path(self.path).write_text(json.dumps(data))
        with patch.object(fp, "_geo_fetch_json", return_value={"timezone": "Asia/Tokyo"}) as m:
            fp.get_profile(self.cfg, "geo-acc", proxy=self.PROXY)
            self.assertEqual(m.call_count, 1)

    def test_failure_timeout_invalid_fall_back_without_raising(self):
        original = self.base["timezone"]
        cases = [
            {"side_effect": TimeoutError("timeout")},
            {"side_effect": OSError("proxy down")},
            {"return_value": {"success": True, "timezone": "Mars/Olympus"}},
            {"return_value": {"success": False}},
            {"return_value": None},
            {"return_value": {"timezone": 123}},
        ]
        for i, kw in enumerate(cases):
            fp._GEO_FAIL_CACHE.clear()
            with patch.object(fp, "_geo_fetch_json", **kw):
                p = fp.get_profile(self.cfg, "geo-acc", proxy=self.PROXY)
            self.assertEqual(p["timezone"], original, kw)
            self.assertNotIn("geo_proxy_hash", self._stored())
        # 失败退避：短时间内不重复查询
        fp._GEO_FAIL_CACHE.clear()
        with patch.object(fp, "_geo_fetch_json", side_effect=TimeoutError("t")) as m:
            fp.get_profile(self.cfg, "geo-acc", proxy=self.PROXY)
            n = m.call_count
            fp.get_profile(self.cfg, "geo-acc", proxy=self.PROXY)
            self.assertEqual(m.call_count, n)

    def test_refresh_failure_keeps_last_geo_timezone(self):
        with patch.object(fp, "_geo_fetch_json", return_value={"timezone": "Asia/Tokyo"}):
            fp.get_profile(self.cfg, "geo-acc", proxy=self.PROXY)
        data = json.loads(Path(self.path).read_text())
        data["profiles"]["geo-acc"]["geo_checked_at"] = int(time.time()) - 90000
        Path(self.path).write_text(json.dumps(data))
        with patch.object(fp, "_geo_fetch_json", side_effect=TimeoutError("t")):
            p = fp.get_profile(self.cfg, "geo-acc", proxy=self.PROXY)
        self.assertEqual(p["timezone"], "Asia/Tokyo")

    def test_toggle_disables_lookup_and_no_proxy_skips(self):
        os.environ["MUSE2API_FINGERPRINT_GEO_TZ"] = "0"
        with patch.object(fp, "_geo_fetch_json", side_effect=AssertionError("network")) as m:
            p = fp.get_profile(self.cfg, "geo-acc", proxy=self.PROXY)
            self.assertEqual(m.call_count, 0)
        self.assertEqual(p["timezone"], self.base["timezone"])
        os.environ["MUSE2API_FINGERPRINT_GEO_TZ"] = "1"
        with patch.object(fp, "_geo_fetch_json", side_effect=AssertionError("network")) as m:
            p = fp.get_profile(self.cfg, "geo-acc", proxy=None)
            p2 = fp.get_profile(self.cfg, "geo-acc")
            self.assertEqual(m.call_count, 0)
        self.assertEqual(p["timezone"], self.base["timezone"])
        self.assertEqual(p2, p)

    def test_no_proxy_credentials_written_to_store(self):
        with patch.object(fp, "_geo_fetch_json", return_value={"timezone": "Asia/Tokyo", "country_code": "JP",
                                                                "ip": "203.0.113.9"}):
            fp.get_profile(self.cfg, "geo-acc", proxy=self.PROXY)
        raw = Path(self.path).read_text()
        for secret in ("geo-pass-SECRET", "geo-user-xyz", "proxy.example.test", "2222", "203.0.113.9"):
            self.assertNotIn(secret, raw)
        self.assertEqual(oct(os.stat(self.path).st_mode & 0o777), "0o600")

    def test_proxy_hash_normalizes_and_ignores_password(self):
        h = fp.proxy_geo_hash(self.PROXY)
        self.assertEqual(h, fp.proxy_geo_hash({**self.PROXY, "server": "http://PROXY.example.test:2222/"}))
        self.assertEqual(h, fp.proxy_geo_hash({"server": "http://geo-user-xyz:whatever@proxy.example.test:2222"}))
        self.assertNotEqual(h, fp.proxy_geo_hash(self.PROXY2))
        self.assertIsNone(fp.proxy_geo_hash(None))
        self.assertIsNone(fp.proxy_geo_hash({"server": "ftp://x:1"}))

    def test_engine_passes_proxy_to_profile(self):
        sys.path.insert(0, str(ROOT))
        from engine import MuseEngine
        eng = MuseEngine.__new__(MuseEngine)
        eng.cfg = SimpleNamespace(data_dir=self.tmp, chromium=None)
        seen = {}

        class Page:
            def send(self, method, params=None):
                seen[method] = params
                return {}
        with patch.object(fp, "_geo_fetch_json", return_value={"timezone": "Asia/Tokyo", "country_code": "JP"}):
            prof = eng._apply_account_fingerprint(Page(), "geo-acc", proxy=self.PROXY)
        self.assertEqual(prof["timezone"], "Asia/Tokyo")
        self.assertEqual(seen["Emulation.setTimezoneOverride"], {"timezoneId": "Asia/Tokyo"})

    def test_timezone_verification_retries_on_mismatch(self):
        prof = dict(self.base, timezone="Asia/Tokyo")
        state = {"tz": "Asia/Riyadh", "sets": 0}

        class Page:
            def send(self, method, params=None):
                if method == "Emulation.setTimezoneOverride":
                    state["sets"] += 1
                    if state["sets"] >= 2:
                        state["tz"] = params["timezoneId"]
                return {}

            def js(self, expr):
                return state["tz"]
        failed = fp.apply_to_page(Page(), prof)
        self.assertEqual(failed, [])
        self.assertEqual(state["tz"], "Asia/Tokyo")
        self.assertEqual(state["sets"], 2)

        class Stuck(Page):
            def send(self, method, params=None):
                return {}
        state["tz"] = "Asia/Riyadh"
        failed = fp.apply_to_page(Stuck(), prof)
        self.assertIn("Emulation.setTimezoneOverride.verify", failed)

    def test_concurrent_geo_lookup_is_coalesced(self):
        calls = []
        started = __import__("threading").Event()
        release = __import__("threading").Event()

        def fake(url, proxy, timeout):
            calls.append(url)
            started.set()
            release.wait(2)
            return {"success": True, "timezone": "Asia/Tokyo", "country_code": "JP"}

        results = []

        def worker():
            results.append(fp.get_profile(self.cfg, "geo-acc", proxy=self.PROXY)["timezone"])

        # Only release the in-flight lookup once all 4 workers have entered the
        # coalescing helper; otherwise a late thread starts its own lookup (timing flake).
        entered = []
        real_once = fp._resolve_proxy_timezone_once

        def counting_once(*a, **k):
            entered.append(1)
            return real_once(*a, **k)

        with patch.object(fp, "_geo_fetch_json", side_effect=fake),                 patch.object(fp, "_resolve_proxy_timezone_once", side_effect=counting_once):
            threads = [__import__("threading").Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            self.assertTrue(started.wait(2))
            deadline = __import__("time").time() + 2
            while len(entered) < 4 and __import__("time").time() < deadline:
                __import__("time").sleep(0.005)
            release.set()
            for t in threads:
                t.join(3)
        self.assertEqual(results, ["Asia/Tokyo"] * 4)
        self.assertEqual(len(calls), 1)

    def test_geo_fetch_rejects_redirects_and_oversize(self):
        class Resp:
            def __init__(self, status, chunks):
                self.status_code = status
                self._chunks = chunks
            def iter_content(self, n):
                for c in self._chunks:
                    yield c
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        seen = {}

        def fake_get(url, timeout=None, stream=None, allow_redirects=None, headers=None, **kw):
            seen["allow_redirects"] = allow_redirects
            seen["timeout"] = timeout
            seen["url"] = url
            if "redirect" in url:
                return Resp(302, [b"{}"])
            return Resp(200, [b"x" * (fp.GEO_MAX_BYTES + 10)])

        class Ctx:
            def __enter__(self):
                return {}
            def __exit__(self, *a):
                return False

        with patch("requests.get", side_effect=fake_get), \
                patch("proxy.request_proxy_context", return_value=Ctx()):
            self.assertIsNone(fp._geo_fetch_json("https://ipwho.is/redirect", self.PROXY, 1))
            self.assertIs(seen["allow_redirects"], False)
            self.assertIsNone(fp._geo_fetch_json("https://ipwho.is/", self.PROXY, 1))

    def test_malformed_geo_json_falls_back(self):
        original = self.base["timezone"]
        with patch.object(fp, "_geo_fetch_json", side_effect=ValueError("bad json")):
            p = fp.get_profile(self.cfg, "geo-acc", proxy=self.PROXY)
        self.assertEqual(p["timezone"], original)

    def test_socks_proxy_hash_and_fail_open(self):
        proxy = {"server": "socks5://127.0.0.1:1080", "username": "u", "password": "p"}
        self.assertTrue(fp.proxy_geo_hash(proxy))
        with patch.object(fp, "_geo_fetch_json", side_effect=OSError("socks down")):
            p = fp.get_profile(self.cfg, "geo-acc", proxy=proxy)
        self.assertEqual(p["timezone"], self.base["timezone"])
        raw = Path(self.path).read_text()
        self.assertNotIn("socks5://", raw)
        self.assertNotIn("password", raw)


import time  # noqa: E402


def _browser_check():
    """真实 headless Chrome 验证：两个账号指纹不同、同账号稳定、自动化特征被隐藏。"""
    sys.path.insert(0, str(ROOT))
    from config import Config
    from engine import MuseEngine
    tmp = tempfile.mkdtemp(prefix="muse-fp-browser-")
    port = 19477
    cfg = Config(base_dir=tmp, profile_root=tmp + "/profiles", cdp_port=port)
    eng = MuseEngine(cfg)
    probe = """(function(){
      var c = document.createElement('canvas'); c.width = 64; c.height = 32;
      var x = c.getContext('2d'); x.fillStyle = '#f60'; x.fillRect(0,0,64,32);
      x.fillStyle = '#069'; x.font = '14px Arial'; x.fillText('muse2api fp', 2, 20);
      var d1 = c.toDataURL(); var d2 = c.toDataURL();
      var g = document.createElement('canvas').getContext('webgl');
      var dbg = g && g.getExtension('WEBGL_debug_renderer_info');
      return {
        ua: navigator.userAgent, platform: navigator.platform, webdriver: navigator.webdriver,
        cores: navigator.hardwareConcurrency, mem: navigator.deviceMemory, langs: navigator.languages,
        sw: screen.width, sh: screen.height, tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
        locale: Intl.DateTimeFormat().resolvedOptions().locale,
        uaDataPlatform: navigator.userAgentData && navigator.userAgentData.platform,
        brands: navigator.userAgentData && navigator.userAgentData.brands.map(function(b){return b.brand + '/' + b.version}).join(','),
        vendor: dbg ? g.getParameter(dbg.UNMASKED_VENDOR_WEBGL) : null,
        renderer: dbg ? g.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : null,
        canvas: d1, canvasStable: d1 === d2, chrome: !!window.chrome,
        plugins: navigator.plugins.length, dpr: window.devicePixelRatio,
        fnNative: Function.prototype.toString.call(navigator.permissions.query).indexOf('[native code]') !== -1
      };
    })()"""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"<html><body>fp</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    # navigator.userAgentData 只在安全上下文/HTTP(S) 页面可用，about:blank 与 data: 不暴露
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    results = {}
    try:
        eng.start()
        for acc in ("browser-A", "browser-B", "browser-A"):
            page = eng._open_page()
            eng.page = page
            profile = eng._apply_account_fingerprint(page, acc)
            page.send("Page.navigate", {"url": f"http://127.0.0.1:{srv.server_port}/"})
            import time
            time.sleep(1.0)
            res = page.js(probe)
            results.setdefault(acc, []).append((profile, res))
            eng.close_current_page()
    finally:
        eng.stop()
        shutil.rmtree(tmp, ignore_errors=True)
        srv.shutdown()
    (pa, a1), (_, a2) = results["browser-A"]
    (pb, b1), = results["browser-B"]
    for prof, res in ((pa, a1), (pb, b1), (pa, a2)):
        assert res["ua"] == prof["user_agent"], (res["ua"], prof["user_agent"])
        assert "Headless" not in res["ua"]
        assert res["platform"] == prof["platform"], res
        assert res.get("webdriver") in (None, False), res["webdriver"]
        assert res["cores"] == prof["hardware_concurrency"], res
        assert res["mem"] == prof["device_memory"], res
        assert list(res["langs"]) == prof["languages"], res
        applied = fp.applied_screen(prof)
        assert (res["sw"], res["sh"]) == (applied["width"], applied["height"]), res
        assert res["tz"] == prof["timezone"], res
        assert res["renderer"] == prof["webgl_renderer"], res
        assert res["vendor"] == prof["webgl_vendor"], res
        assert res["uaDataPlatform"] == prof["user_agent_metadata"]["platform"], res
        assert res["canvasStable"], "canvas output must be stable within an account"
        assert res["chrome"] and res["fnNative"], res
        assert res["dpr"] == prof["device_scale_factor"], res
    assert a1["canvas"] == a2["canvas"], "same account must keep identical canvas fingerprint"
    print("BROWSER OK", json.dumps({k: v for k, v in a1.items() if k != "canvas"}, ensure_ascii=False))
    print("BROWSER B", json.dumps({k: v for k, v in b1.items() if k != "canvas"}, ensure_ascii=False))
    print("canvas differs across accounts:", a1["canvas"] != b1["canvas"])


if __name__ == "__main__":
    result = unittest.main(exit=False, verbosity=1).result
    if os.environ.get("MUSE2API_FP_BROWSER") == "1" and result.wasSuccessful():
        _browser_check()
    sys.exit(0 if result.wasSuccessful() else 1)
