import assert from 'node:assert/strict';
import fs from 'node:fs';
import { createRequire } from 'node:module';
const {chromium} = createRequire(new URL('../../clients/web-console/package.json',import.meta.url))('playwright');
const [base, file] = process.argv.slice(2);
assert.equal(new URL(base).hostname, '127.0.0.1', 'probe accepts only a loopback test server');
const chromiumOptions = process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : {};
const browser = await chromium.launch(chromiumOptions);
try {
 const page = await browser.newPage();
 const responses = [];
 page.on('response', r=>{
   const u = new URL(r.url());
   if (u.pathname === '/v1/dashboard' || u.pathname.startsWith('/v1/memory')) responses.push([u.pathname+u.search, Date.now(), r.status()]);
 });
 const r = await page.request.post(base+'/v1/auth/login',{data:{username:'tester',password:'tester-password'},headers:{Origin:base}});
 assert.equal(r.status(),200,await r.text());
 const dashboardResponse = scope => res => {
   const url = new URL(res.url());
   return url.pathname === '/v1/dashboard' && url.searchParams.get('scope') === scope
     && url.searchParams.get('layout') === 'overview';
 };
 const coreFetch = page.waitForResponse(dashboardResponse('core'));
 const detailFetch = page.waitForResponse(dashboardResponse('details'));
 let start = Date.now();
 await page.goto(base+'/dashboard');
 await page.getByRole('button', {name:'查看今天', exact:true}).click();
 await page.getByTestId('dash-此刻').getByText('暂无当前活动记录').waitFor({timeout:7000});
 const coreVisible = Date.now()-start;
 const [core, details] = await Promise.all([coreFetch, detailFetch]);
 assert.equal(core.status(), 200);
 assert.equal(details.status(), 200);
 await page.getByTestId('dash-近期生活').getByText('近三天暂无记录').waitFor();
 const dashAll = Date.now()-start;
 const [dcore, ddetails] = [core, details].map(res => {
   const url = new URL(res.url());
   return responses.find(i => i[0] === url.pathname + url.search);
 });
 assert.ok(dcore && ddetails,JSON.stringify(responses));
 assert.ok(dcore[1] < ddetails[1]);
 console.log('DASH',JSON.stringify({coreVisible,dashAll,coreResponse:dcore[1]-start,detailsResponse:ddetails[1]-start}));
 start = Date.now();
 await page.goto(base+'/memory?tab=content');
 await page.getByRole('button',{name:'列表',exact:true}).click();
 await page.getByTestId('mem-results').waitFor();
 const memoryVisible=Date.now()-start;
 const noEarly=responses.filter(i=>i[0].startsWith('/v1/memory/objects')).length;
 assert.equal(noEarly,0);
 const objPromise=page.waitForResponse(res=>new URL(res.url()).pathname==='/v1/memory/objects');
 await page.locator('[aria-controls="mem-discovery-filters"]').click();
 const obj=await objPromise;
 assert.equal(obj.status(),200);
 const objectCount = responses.filter(i=>i[0].startsWith('/v1/memory/objects')).length;
 assert.equal(objectCount,1);
 console.log('MEM',JSON.stringify({memoryVisible,noEarly,objectCount}));
 const cdp=await page.context().newCDPSession(page);
 await cdp.send('Network.enable');
 await cdp.send('Network.emulateNetworkConditions',{offline:false,latency:25,downloadThroughput:25*1024*1024,uploadThroughput:300*1024,connectionType:'wifi'});
 await page.getByTestId('mem-import-entry').click();
 const first=page.waitForResponse(res=>new URL(res.url()).pathname==='/v1/memory/import/preview',{timeout:45_000});
 start=Date.now();
 await page.getByTestId('import-file-input').setInputFiles(file);
 const p=await first;
 assert.equal(p.status(),200);
 await page.getByTestId('import-accepted-value').waitFor();
 const preview=Date.now()-start;
 const second=page.waitForResponse(res=>new URL(res.url()).pathname==='/v1/memory/import/commit',{timeout:45_000});
 start=Date.now();
 await page.getByTestId('import-confirm').click();
 const c=await second;
 assert.equal(c.status(),200);
 await page.getByTestId('import-result-imported').waitFor();
 assert.equal((await page.getByTestId('import-result-imported').locator('.import-count-block__value').textContent()).trim(),'960');
 console.log('UPLOAD',JSON.stringify({bytes:fs.statSync(file).size,preview,commit:Date.now()-start}));
} finally {
 await browser.close();
}
