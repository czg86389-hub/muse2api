import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync(new URL('../extension/popup.js', import.meta.url), 'utf8');

function languageFixture(language, saved = null) {
  const elements = new Map();
  const element = id => {
    if (!elements.has(id)) elements.set(id, {value: '', innerHTML: '', textContent: '', className: '', style: {}, addEventListener() {}});
    return elements.get(id);
  };
  const document = {getElementById: element, querySelectorAll: () => [], documentElement: {}, title: 'Muse2API Cookie 导入'};
  const context = vm.createContext({
    document,
    navigator: {language},
    localStorage: {getItem: () => saved, setItem() {}},
    chrome: {runtime: {getManifest: () => ({version: '1.0.5'})},
             storage: {local: {get: async () => ({}), set: async () => {}, remove: async () => {}}},
             tabs: {query: async () => []}},
  });
  vm.runInContext(source, context);
  return {context, document, element};
}

{
  const f = languageFixture('pt-BR');
  assert.equal(vm.runInContext('LANG', f.context), 'pt');
  assert.equal(f.document.documentElement.lang, 'pt-BR');
  assert.equal(f.element('langSel').value, 'pt');
  assert.equal(f.element('extensionVersion').textContent, 'v1.0.5');
assert.equal(vm.runInContext("t('Muse2API Cookie 导入')", f.context), 'Importação de Cookies do Muse2API');
  assert.equal(vm.runInContext("t('正在读取当前{window}窗口的 muse.ai Cookie…', {window:'normal'})", f.context),
    'Lendo os cookies do muse.ai desta janela normal…');
  assert.equal(vm.runInContext("t('没读到 muse.ai 的 Cookie。\\n请先在这个浏览器里打开并登录 https://muse.ai/ ，再回来点一次。')", f.context),
    'Não encontrei a sessão do muse.ai.\nAbra https://muse.ai/ neste navegador, entre na sua conta e tente novamente.');
}

assert.equal(vm.runInContext("t('Muse2API Cookie 导入')", languageFixture('en-US').context), 'Muse2API Cookie Import');
assert.equal(vm.runInContext("t('Muse2API Cookie 导入')", languageFixture('zh-CN').context), 'Muse2API Cookie 导入');
assert.equal(vm.runInContext("LANG", languageFixture('en-US', 'pt').context), 'pt', 'saved language choice wins');

console.log('PASS: Portuguese auto-detection, stored choice, dynamic text and existing English/Chinese languages');
