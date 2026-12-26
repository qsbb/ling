/* Drive the production SPA against the isolated loopback test app. */
const assert = require("node:assert/strict");
const {createRequire} = require("node:module");
const {join} = require("node:path");
const fromConsole = createRequire(join(__dirname, "../../../clients/web-console/package.json"));
const {chromium} = fromConsole("playwright");

async function main() {
  const origin = new URL(process.argv[2]);
  assert.equal(origin.protocol, "http:");
  assert.equal(origin.hostname, "127.0.0.1");
  const browser = await chromium.launch({headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 390, height: 844}});
    page.setDefaultTimeout(12000);
    const problems = [];
    page.on("pageerror", error => problems.push(error.name));
    page.on("response", response => {
      const path = new URL(response.url()).pathname;
      if (path.startsWith("/v1/desktop") && response.status() >= 400) {
        problems.push([path, response.status()]);
      }
    });
    await page.goto(origin.href);
    await page.getByLabel("用户名").fill("tester");
    await page.getByLabel("密码", {exact: true}).fill("tester-password");
    await page.getByRole("button", {name: "登录", exact: true}).click();
    await page.waitForURL("**/dashboard");
    await page.goto(new URL("/desktop?tab=computer", origin).href);
    const area = page.getByTestId("computer-use");
    const button = name => area.getByRole("button", {name, exact: true});
    await page.getByTestId("desktop-resume").click();
    await page.getByTestId("desktop-pause").waitFor();
    await button("设置授权").click();
    await area.getByLabel("允许的操作").selectOption("operate");
    assert(await area.getByLabel("每次输入前由我确认").isChecked());
    await button("确认授权").click();
    const goal = "只给东岸渡口加一个标记，再另存副本";
    await area.getByLabel("目标", {exact: true}).fill(goal);
    assert.equal(await area.getByLabel("如何核实").inputValue(), "copy");
    await button("开始任务").click();
    for (const [index, name] of ["东岸 · 渡口", "另存副本", "保存副本"].entries()) {
      const pending = area.getByRole("article")
        .filter({hasText: "等你确认"})
        .filter({hasText: "渡口路线图 · " + name});
      const step = pending.getByText("第 " + (index + 1) + " 步 · 激活控件", {exact: true});
      await step.waitFor();
      if (name === "另存副本") {
        // Lose the page state while approval is pending, then resume on a larger screen.
        await page.setViewportSize({width: 1440, height: 940});
        await page.reload();
        await step.waitFor();
      }
      assert(await page.locator("html").evaluate(el => el.scrollWidth <= el.clientWidth + 1));
      await pending.getByRole("button", {name: "允许这一步"}).click();
    }
    await area.getByText("已发现副本", {exact: true}).waitFor();
    await area.getByText("已核对指定位置出现新的非空副本，未核对内容").waitFor();
    await button("收回授权").click();
    await button("设置授权").waitFor();
    await area.getByRole("article").getByText("手动任务", {exact: true}).waitFor();
    assert.equal(await area.getByText(goal, {exact: true}).count(), 0);
    assert.deepEqual(problems, []);
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
