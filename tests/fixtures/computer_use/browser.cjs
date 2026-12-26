/* Offline test driver. Read rendered labels/pixels only. No application state or page script. */
const {createRequire} = require("node:module");
const {join} = require("node:path");
const {pathToFileURL} = require("node:url");
const {createInterface} = require("node:readline");
const fromConsole = createRequire(join(__dirname, "../../../clients/web-console/package.json"));
const {chromium} = fromConsole("playwright");

async function main() {
  const [flags, directory] = process.argv.slice(2);
  const browser = await chromium.launch({headless: true});
  try {
    const page = await browser.newPage({offline: true, acceptDownloads: true,
      viewport: {width: flags.includes("reverse") ? 700 : 980, height: 800}});
    page.setDefaultTimeout(3000);
    const timetable = new URLSearchParams(flags).has("timetable");
    const input = pathToFileURL(join(__dirname, timetable ? "timetable.html" : "ferry.html"));
    input.search = flags;
    await page.goto(input.href);
    let outputs = 0;
    const messages = createInterface({input: process.stdin});
    for await (const line of messages) {
      const request = JSON.parse(line);
      if (request.kind === "end") break;
      if (request.kind === "invoke") {
        const button = page.getByRole("button", {name: request.name, exact: true});
        if (request.name === "保存副本") {
          const [file] = await Promise.all([page.waitForEvent("download"),button.click()]);
          outputs++;
          const name = file.suggestedFilename();
          if (name !== "ferry-copy.json") throw Error("Unexpected output");
          await file.saveAs(join(directory, outputs > 1 ? outputs + "-" + name : name));
        } else {
          await button.click();
        }
      } else if (request.kind === "user") {
        await page.getByLabel("补充地名").fill(request.name);
        await page.getByRole("button", {name: "加到西岸"}).click();
      } else if (request.kind === "click") {
        await page.mouse.click(request.x, request.y);
      } else if (request.kind !== "read") {
        throw Error("Unknown command");
      }
      const buttons = async area => (await area.getByRole("button").allTextContents())
        .map(v => v.replace(/\s+/gu," ").trim());
      const names = await buttons(page);
      const dialog = page.locator(":modal");
      const modal = await dialog.count() ? {
        title: await dialog.getByRole("heading").innerText(),
        text: await dialog.getByRole("paragraph").innerText(), names: await buttons(dialog),
      } : null;
      const text = await page.locator("output").textContent();
      const image = request.pixels ? (await page.screenshot()).toString("base64") : null;
      console.log(JSON.stringify({names, text, modal, image}));
    }
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.stdin.destroy(); process.exitCode = 1; });
