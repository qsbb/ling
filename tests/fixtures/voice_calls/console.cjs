/* Real login, HTTP, WebSocket, audio worklet and playback clock. No request interception. */
const assert = require('node:assert/strict');
const { createRequire } = require('node:module');
const { join } = require('node:path');
const local = createRequire(join(__dirname, '../../../clients/web-console/package.json'));
const { chromium } = local('playwright');

async function main() {
  const origin = new URL(process.argv[2]);
  assert.equal(origin.protocol, 'http:');
  assert.equal(origin.hostname, '127.0.0.1');
  const browser = await chromium.launch({
    args: ['--use-fake-ui-for-media-stream', '--use-fake-device-for-media-stream'],
  });
  const page = await browser.newPage({ viewport: {width: 390, height: 844} });
  page.setDefaultTimeout(16000);
  const errors = [];
  const controls = [];
  page.on('pageerror', e => errors.push(e.name));
  page.on('response', res => {
    const path = new URL(res.url()).pathname;
    if (/voice-calls|call-voices|settings\/publish/.test(path) && !res.ok()) {
      errors.push([path, res.status()]);
    }
  });
  const isCall = socket => socket.url().endsWith('/v1/voice-calls/media');
  page.on('websocket', socket => {
    if (!isCall(socket)) return;
    socket.on('framereceived', ({payload}) => {
      if (typeof payload !== 'string') return;
      const {type, state, confirmed_until, code, reason} = JSON.parse(payload);
      controls.push({type, state, confirmed_until, code, reason});
    });
  });
  try {
    const button = (name, root = page) => root.getByRole('button', {name, exact:true});
    await page.goto(origin.href);
    await page.getByLabel('用户名').fill('tester');
    await page.getByLabel('密码', {exact: true}).fill('tester-password');
    await button('登录').click();
    await page.waitForURL('**/dashboard');
    await page.goto(new URL('/settings/model?tab=providers', origin).href);
    const settings = page.locator('.pm-root');
    await button('新增供应商', settings).click();
    await settings.getByLabel('显示名称 / ID').fill('live');
    await settings.getByLabel('接口协议').selectOption('dashscope_call');
    const workspace = settings.getByLabel('API Base URL');
    await workspace.fill('https://example.invalid');
    assert(await button('预览改动', settings).isDisabled());
    await workspace.fill('https://ws-test.cn-beijing.maas.aliyuncs.com');
    await button('预览改动', settings).click();
    const saved = page.waitForResponse(res => res.url().endsWith('/v1/settings/models') && res.request().method() === 'PUT');
    await button('保存', settings).click();
    assert((await saved).ok());
    await settings.getByLabel('新 API Key').fill('sample-credentials');
    const prompt = page.waitForEvent('dialog');
    const saveKey = button('保存密钥', settings).click();
    const confirmation = await prompt;
    assert.match(confirmation.message(), /密钥会立即生效/);
    await confirmation.accept();
    await saveKey;
    await settings.getByText('密钥已单独更新', {exact:true}).waitFor();

    await page.goto(new URL('/settings/dialogue?tab=voice', origin).href);
    await page.getByLabel('声线来源').selectOption('clone');
    await page.getByLabel('百炼音色 ID').fill('sample-voice');
    await page.getByLabel('本地名称').fill('暮雨');
    await page.getByText('我已确认有权使用所选声线').click();
    await button('核验并添加').click();
    await button('试听').waitFor();
    assert(await button('选用此声线').isDisabled());
    await page.getByLabel('试听内容').selectOption('quiet');
    await button('试听').click();
    await button('选用此声线').click();
    const voiceTab = page.getByTestId('dialogue-tab-voice');
    const pending = page.getByRole('tab', {name:'语音，有未保存修改'});
    await pending.waitFor();
    await page.getByTestId('dialogue-tab-replies').click();
    await voiceTab.click();
    await button('解除绑定').click();
    await pending.waitFor({state:'hidden'});
    await button('选用此声线').click();
    await pending.waitFor();
    for (const width of [1440, 320]) {
      await page.setViewportSize({width, height:844});
      for (const theme of ['light', 'dark']) {
        await page.evaluate(mode => { document.documentElement.dataset.theme = mode; }, theme);
        assert(await page.getByTestId('call-voices').evaluate(el => el.scrollWidth <= el.clientWidth + 1));
        assert(await page.locator('html').evaluate(el => el.scrollWidth <= el.clientWidth + 1));
      }
    }
    await page.setViewportSize({width:390, height:844});
    async function publishBinding() {
      const draft = page.waitForRequest(req => req.url().endsWith('/v1/settings/draft') && req.method() === 'PUT');
      const publish = page.waitForResponse(res => res.url().endsWith('/v1/settings/publish'));
      await button('保存并发布').click();
      const patch = (await draft).postDataJSON().dialogue;
      assert.deepEqual(Object.keys(patch), ['call_voices']);
      assert((await publish).ok());
      await pending.waitFor({state:'hidden'});
      return patch.call_voices;
    }
    assert.equal(Object.keys(await publishBinding()).length, 1);

    await page.goto(new URL('/s/' + process.argv[3], origin).href);
    await button('语音通话').click();
    const dialog = page.getByTestId('voice-call-overlay');
    await dialog.getByText(/暮雨/).waitFor();
    await dialog.getByText('本次显示实时字幕').click();
    // A final transcript is visible before the turn is accepted. Muting then can discard it.
    const accepted = page.waitForEvent('websocket', isCall).then(socket =>
      socket.waitForEvent('framereceived', ({payload}) => {
        if (typeof payload !== 'string') return false;
        const event = JSON.parse(payload);
        return event.type === 'input.accepted' && event.source === 'asr';
      }));
    await Promise.all([
      accepted,
      button('开麦拨号', dialog).click(),
      dialog.getByText(/周日去哪里/).waitFor(),
    ]);
    await button('静音', dialog).click();
    await dialog.getByText(/去河边吧/).waitFor();
    const waitForQuiet = async () => {
      await dialog.getByRole('button', {name:'打断', disabled:true}).waitFor();
    };
    await waitForQuiet();
    await dialog.getByLabel('通话中输入文字').fill('那几点出发？');
    await button('发送', dialog).click();
    await dialog.getByText(/下午两点/).waitFor();
    await waitForQuiet();
    assert(await page.locator('html').evaluate(el => el.scrollWidth <= el.clientWidth + 1));
    await button('挂断', dialog).click();
    await dialog.waitFor({state:'detached'});
    await page.reload();
    const messages = page.locator('[data-sequence]');
    for (const text of ['周日去哪里', '去河边吧。', '那几点出发？', '下午两点。']) {
      await messages.getByText(text, {exact:true}).waitFor();
    }
    assert.equal(await messages.getByText('周四去哪里', {exact:true}).count(), 0);
    await page.goto(new URL('/settings/dialogue?tab=voice', origin).href);
    await button('解除绑定').click();
    assert.deepEqual(await publishBinding(), {});
    await page.reload();
    await button('选用此声线').waitFor();
    assert.equal(await button('解除绑定').count(), 0);
    assert.deepEqual(errors, []);
    assert.deepEqual(controls.filter(c => c.type === 'settled').map(c => [c.state,c.confirmed_until]),
      Array(3).fill(['completed',4800]));
  } catch (e) {
    console.error('UI errors', errors, 'control states', controls.map(c => c.code || c.reason || c.type));
    throw e;
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode=1; });
