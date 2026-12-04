from pathlib import Path
import json
root=Path(__file__).resolve().parents[1]
m=json.loads((root/'extension/manifest.json').read_text(encoding='utf-8'))
assert m['version']=='1.0.5'
html=(root/'admin.html').read_text(encoding='utf-8')
assert 'id="extensionUpgradeNotice"' in html and '"extension-upgrade-notice":' in html
assert '手动升级浏览器插件至 1.0.5' in html
assert 'Important: manually upgrade the extension to 1.0.5' in html
assert 'separately for each browser profile' in html
assert 'href="/admin/extension"' in html
assert "releases/download/" not in html.split('id="extensionUpgradeNotice"', 1)[1].split('</div>', 1)[0]
assert 'id="extensionVersion"' in (root/'extension/popup.html').read_text(encoding='utf-8')
assert '@version      1.1.2' in (root/'tools/muse2api_cookie_importer.user.js').read_text(encoding='utf-8')
print('PASS: bilingual upgrade notice, version badge, release instructions and download link')
