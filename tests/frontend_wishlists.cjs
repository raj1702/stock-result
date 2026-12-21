/*
 * Offline browser checks for named wishlists. Requires Node 18+ and Chrome.
 * Run: node tests/frontend_wishlists.cjs [project-root]
 * Optional: CHROME_BIN=/path/to/chrome node tests/frontend_wishlists.cjs
 * On macOS with VS Code's bundled Node:
 * ELECTRON_RUN_AS_NODE=1 '/Applications/Visual Studio Code.app/Contents/MacOS/Code' tests/frontend_wishlists.cjs
 * Application fetches are mocked; HTTP(S) browser requests are blocked.
 * Profiles and screenshots are written to a new temporary directory, printed below.
 */
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const {spawn} = require('node:child_process');
const assert = require('node:assert/strict');

const project = process.argv.slice(2).find(argument => !argument.startsWith('--')) || path.resolve(__dirname, '..');
const artifacts = fs.mkdtempSync(path.join(os.tmpdir(), 'resultlens-wishlists-'));
const template = fs.readFileSync(path.join(project, 'src/templates/index.html'), 'utf8');
const wishlistScript = fs.readFileSync(path.join(project, 'src/static/wishlist.js'), 'utf8');
function authenticatedMarkup(input, authenticated = true) {
  const active = [true];
  return input.split(/({%[\s\S]*?%})/).map(part => {
    if (!part.startsWith('{%')) return active.every(Boolean) ? part : '';
    const directive = part.slice(2, -2).trim();
    if (directive === 'if current_user') active.push(authenticated);
    else if (directive === 'if not current_user') active.push(!authenticated);
    else if (directive === 'else') active[active.length - 1] = !active.at(-1);
    else if (directive === 'endif') active.pop();
    else if (!directive.startsWith('include ')) throw new Error('Unrecognized template directive: ' + directive);
    return '';
  }).join('').replace(/{{\s*current_user.email\|e\s*}}/g, 'test@example.invalid')
    .replace(/{{\s*\(current_user is not none\)\|tojson\s*}}/g, String(authenticated));
}
const markup = authenticatedMarkup(template);
const inlineScripts = [...markup.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)]
  .filter(match => !/\bsrc\s*=/.test(match[1]) && match[2].includes("const form = document.getElementById('search-form')")).map(match => match[2]);
assert.equal(inlineScripts.length, 1, 'Expected one inline main application script');
const html = markup.replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi, '')
  .replace(/<link[^>]+href=["']https?:[^>]*>/gi, '');
assert.ok(!html.includes('{%') && !html.includes('{{'), 'Unprocessed template markup');

const browser = spawn(process.env.CHROME_BIN || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', [
  '--headless', '--remote-debugging-pipe', '--no-first-run', '--disable-extensions',
  '--disable-background-networking', '--disable-sync', '--use-mock-keychain',
  '--user-data-dir=' + path.join(artifacts, 'chrome-profile'),
], {stdio: ['ignore', 'ignore', 'ignore', 'pipe', 'pipe']});
let sequence = 0, buffer = '';
const pending = new Map();
const events = [];
browser.stdio[4].setEncoding('utf8');
browser.stdio[4].on('data', chunk => {
  buffer += chunk;
  let end;
  while ((end = buffer.indexOf('\0')) !== -1) {
    const message = JSON.parse(buffer.slice(0, end));
    buffer = buffer.slice(end + 1);
    if (!pending.has(message.id)) { events.push(message); continue; }
    const {resolve, reject, timer} = pending.get(message.id);
    clearTimeout(timer); pending.delete(message.id);
    message.error ? reject(new Error(message.error.message)) : resolve(message.result);
  }
});
function send(method, params = {}, sessionId) {
  return new Promise((resolve, reject) => {
    const id = ++sequence;
    const timer = setTimeout(() => { pending.delete(id); reject(new Error('Timeout: ' + method)); }, 15000);
    pending.set(id, {resolve, reject, timer});
    browser.stdio[3].write(JSON.stringify({id, method, params, sessionId}) + '\0');
  });
}

const fixture = String.raw`
  Object.defineProperty(window, 'sessionStorage', {value: {getItem:()=>null, setItem:()=>{}, removeItem:()=>{}}, configurable:true});
  Object.defineProperty(window, 'localStorage', {value: {getItem:()=>null, setItem:()=>{}, removeItem:()=>{}}, configurable:true});
  window.testState = {lists: [], items: {}, requests: [], nextListId: 1, heldNews: [], holdNews: false, heldScan: [], bulkRequestCount:0, failBulkNumber:0, alerts: [], errors: []};
  window.alert = value => testState.alerts.push(value);
  window.addEventListener('error', event => testState.errors.push(event.message));
  window.addEventListener('unhandledrejection', event => testState.errors.push(String(event.reason)));
  window.testResponse = (data, status=200) => new Response(JSON.stringify(data), {status, headers:{'Content-Type':'application/json'}});
  window.testMetadata = () => ({wishlists: testState.lists.map(list => ({...list})), limit:5});
  window.testNews = (id, label) => ({items:[{heading:label || 'News for '+id,summary:'Test news',article_link:'https://example.invalid/news',symbols:['AAA'],published_at:'2026-09-13T08:00:00Z'}],count:1,wishlist_empty:false,wishlist_id:id});
  window.fetch = async (rawUrl, options={}) => {
    const url = new URL(String(rawUrl), 'https://resultlens.invalid');
    const method = options.method || 'GET';
    const body = options.body ? JSON.parse(options.body) : {};
    testState.requests.push({url:url.pathname+url.search,method,body});
    if(url.pathname === '/api/plan') return testResponse({plan:'free',stock_limit:5,stocks_remaining:5});
    if(url.pathname === '/api/results-calendar') return testResponse({days:[]});
    if(url.pathname.startsWith('/screener-data/wishlist/')) {
      const id = url.searchParams.get('wishlist_id');
      const symbol = decodeURIComponent(url.pathname.split('/').at(-1));
      const stock = testState.items[id]?.find(item=>item.symbol===symbol);
      if(!stock)throw new Error('Screener request is outside its selected wishlist: '+url.pathname+url.search);
      return new Promise((resolve,reject)=>testState.heldScan.push({id,symbol,stock,resolve,reject}));
    }
    if(url.pathname === '/api/wishlists') {
      if(method === 'GET') return testResponse(testMetadata());
      if(method === 'POST') {
        if(testState.lists.length >= 5) return testResponse({error:'You can create up to 5 wishlists.'},409);
        if(!body.name || !body.name.trim()) return testResponse({error:'Enter a wishlist name.'},400);
        if(testState.lists.some(list=>list.name.toLowerCase()===body.name.trim().toLowerCase())) return testResponse({error:'A wishlist with this name already exists.'},409);
        const wishlist = {id:String(testState.nextListId++),name:body.name.trim(),created_at:'2026-09-13T08:00:00Z'};
        testState.lists.push(wishlist); testState.items[wishlist.id] = [];
        return testResponse({wishlist},201);
      }
    }
    if(url.pathname.startsWith('/api/wishlist')) {
      const id = String(body.wishlist_id || url.searchParams.get('wishlist_id') || '');
      if(!id) throw new Error('Unscoped wishlist request: '+url.pathname+' '+method);
      const list = testState.lists.find(list=>list.id===id);
      if(!list) return testResponse({error:'Wishlist not found.'},404);
      if(url.pathname === '/api/wishlist/news') {
        if(testState.holdNews) return new Promise((resolve,reject)=>testState.heldNews.push({id,resolve,reject}));
        return testResponse(testNews(id));
      }
      if(url.pathname === '/api/wishlist' && method === 'GET') return testResponse({items:testState.items[id].slice(),count:testState.items[id].length});
      if(url.pathname === '/api/wishlist' && method === 'POST') {
        const item = {symbol:body.symbol,company:body.company || body.symbol};
        if(!testState.items[id].some(existing=>existing.symbol===item.symbol))testState.items[id].push(item);
        return testResponse({saved:true,item},201);
      }
      if(url.pathname === '/api/wishlist/bulk' && method === 'POST') {
        const items = body.items || [];
        if(items.length>500)return testResponse({error:'Save at most 500 stocks per request.'},400);
        testState.bulkRequestCount++;
        if(testState.bulkRequestCount===testState.failBulkNumber)return testResponse({error:'Test second batch failed.'},503);
        let count = 0;
        for(const item of items)if(!testState.items[id].some(existing=>existing.symbol===item.symbol)){testState.items[id].push(item);count++;}
        return testResponse({saved:true,items:items.slice(),count:items.length},201);
      }
      if(method === 'DELETE') {
        const symbol = decodeURIComponent(url.pathname.split('/').at(-1));
        testState.items[id] = testState.items[id].filter(item=>item.symbol!==symbol);
        return testResponse({removed:true,symbol});
      }
    }
    throw new Error('Unexpected mocked endpoint: '+method+' '+url.pathname);
  };
  window.testFlush = async () => { for(let i=0;i<12;i++)await new Promise(resolve=>setTimeout(resolve,0)); };
  window.testVisible = element => Boolean(element && element.getClientRects().length && getComputedStyle(element).visibility !== 'hidden');
  window.testDescribe = () => [...document.querySelectorAll('[id*="wishlist"], [class*="wishlist"]')].filter(testVisible).map(element=>({tag:element.tagName,id:element.id,class:element.className,text:element.textContent.trim().slice(0,180)}));
`;

async function main() {
  const {targetId} = await send('Target.createTarget', {url:'about:blank'});
  const {sessionId} = await send('Target.attachToTarget', {targetId,flatten:true});
  const page = (method, params) => send(method, params, sessionId);
  const evaluate = async expression => {
    const response = await page('Runtime.evaluate', {expression,awaitPromise:true,returnByValue:true});
    if(response.exceptionDetails)throw new Error(response.exceptionDetails.exception?.description || response.exceptionDetails.text);
    return response.result.value;
  };
  await page('Page.enable');
  await page('Runtime.enable');
  await page('Network.enable');
  await page('Network.setBlockedURLs', {urls:['http://*','https://*']});
  const {frameTree} = await page('Page.getFrameTree');
  await page('Page.setDocumentContent', {frameId:frameTree.frame.id,html});
  await evaluate(fixture);
  await evaluate(wishlistScript);
  await evaluate(inlineScripts[0]);
  await evaluate('testFlush()');
  assert.deepEqual(await evaluate('testState.errors'), [], 'Application startup errors');
  assert.equal(await evaluate('testState.lists.length'), 0, 'No implicit first wishlist');
  console.log('PASS: actual scripts initialize without creating an implicit wishlist');
  await evaluate('openWishlist();testFlush()');
  if(process.argv.includes('--inspect')) {
    console.log(JSON.stringify(await evaluate('testDescribe()'),null,2));
    return;
  }
  const flush = () => evaluate('testFlush()');
  const click = async selector => { await evaluate(`document.querySelector(${JSON.stringify(selector)}).click();void 0;`); await flush(); };
  const create = async name => {
    await evaluate(`document.getElementById('wishlist-name').value=${JSON.stringify(name)};document.getElementById('wishlist-create-form').requestSubmit();void 0;`);
    await flush();
    assert.equal(await evaluate("document.getElementById('wishlist-picker').hidden"),true,await evaluate("document.getElementById('wishlist-picker-error').textContent"));
  };
  await evaluate("window.fixtureHeart=makeWishlistHeart('AAA','Alpha Limited');fixtureHeart.id='fixture-heart';document.body.append(fixtureHeart);fixtureHeart.click();void 0;");
  await flush();
  assert.equal(await evaluate("testVisible(document.getElementById('wishlist-create-form'))"),true);
  assert.equal(await evaluate("document.getElementById('wishlist-create-submit').textContent"),'Create & add');
  await create('Long-term holdings');
  assert.equal(await evaluate('testState.lists.length'),1);
  assert.deepEqual(await evaluate('testState.items["1"].map(item=>item.symbol)'),['AAA']);
  assert.equal(await evaluate('fixtureHeart.getAttribute("aria-pressed")'),'true');
  assert.equal(await evaluate('activeWishlistId'),'1');
  console.log('PASS: first heart opens naming form; Create & add saves only into the new list');

  await click('#fixture-heart');
  await click('#wishlist-picker-new');
  await create('Short-term trading');
  assert.deepEqual(await evaluate('testState.items["2"].map(item=>item.symbol)'),['AAA']);
  await click('#fixture-heart');
  await click('#wishlist-picker-choices [data-wishlist-id="2"]');
  assert.deepEqual(await evaluate('testState.items["2"]'),[]);
  assert.deepEqual(await evaluate('testState.items["1"].map(item=>item.symbol)'),['AAA']);
  assert.equal(await evaluate('fixtureHeart.getAttribute("aria-pressed")'),'true');
  await evaluate("window.fixtureHeartB=makeWishlistHeart('BBB','Beta Limited');fixtureHeartB.id='fixture-heart-b';document.body.append(fixtureHeartB);fixtureHeartB.click();void 0;");
  await flush();
  await click('#wishlist-picker-choices [data-wishlist-id="2"]');
  await click('#wishlist-tabs [role="tab"]:nth-child(1)');
  assert.match(await evaluate("document.getElementById('wishlist-list').textContent"),/Alpha Limited/);
  assert.doesNotMatch(await evaluate("document.getElementById('wishlist-list').textContent"),/Beta Limited/);
  await click('#wishlist-tabs [role="tab"]:nth-child(2)');
  assert.match(await evaluate("document.getElementById('wishlist-list').textContent"),/Beta Limited/);
  assert.doesNotMatch(await evaluate("document.getElementById('wishlist-list').textContent"),/Alpha Limited/);
  assert.equal(await evaluate('activeWishlistNewsId'),'1','News selection remains independent');
  console.log('PASS: stocks can belong to multiple lists; scoped removal and tab contents stay isolated');

  for(const name of ['Dividend income ideas','Stocks to research next','Long names fit on mobile screens']) {
    await click('#wishlist-tabs .wishlist-create-button');
    await create(name);
  }
  assert.equal(await evaluate('testState.lists.length'),5);
  assert.equal(await evaluate("document.querySelectorAll('#wishlist-tabs [role=tab]').length"),5);
  assert.equal(await evaluate("document.querySelector('#wishlist-tabs .wishlist-create-button').disabled"),true);
  assert.equal(await evaluate("document.querySelector('#wishlist-news-tabs .wishlist-create-button').disabled"),true);
  console.log('PASS: five named lists produce five tabs and disable further creation');

  for(const width of [1440,390,320]) {
    await page('Emulation.setDeviceMetricsOverride',{width,height:900,deviceScaleFactor:1,mobile:width<760});
    for(const kind of ['wishlist','news']) {
      await evaluate(`activateIntelligenceTab('${kind}');window.scrollTo(0,0);void 0;`);
      await flush();
      const prefix = kind==='news'?'wishlist-news':'wishlist';
      await click(`#${prefix}-tabs [role="tab"]:last-child`);
      const boxes = await evaluate(`['${prefix}-card','${prefix}-tabs'].map(id=>{const e=document.getElementById(id),r=e.getBoundingClientRect();return {id,left:r.left,right:r.right,width:r.width,clientWidth:e.clientWidth,scrollWidth:e.scrollWidth};})`);
      for(const box of boxes) assert.ok(box.left>=-1 && box.right<=width+1 && box.width>0,JSON.stringify({width,box}));
      const plus = await evaluate(`(()=>{const r=document.querySelector('#${prefix}-tabs .wishlist-create-button').getBoundingClientRect();return {left:r.left,right:r.right,width:r.width};})()`);
      assert.ok(plus.left>=0 && plus.right<=width && plus.width>0,JSON.stringify({width,kind,plus}));
    }
    console.log('PASS: all five tabs and create controls stay inside '+width+'px layouts');
  }

  await evaluate("activateIntelligenceTab('news');testState.holdNews=true;testState.heldNews=[];void 0;");
  await click('#wishlist-news-tabs [role="tab"]:nth-child(1)');
  await click('#wishlist-news-tabs [role="tab"]:nth-child(2)');
  await click('#wishlist-news-tabs [role="tab"]:nth-child(1)');
  assert.deepEqual(await evaluate('testState.heldNews.map(request=>request.id)'),['1','2','1']);
  await evaluate("testState.heldNews[2].resolve(testResponse(testNews('1','LATEST A NEWS')));void 0;");await flush();
  assert.match(await evaluate("document.getElementById('wishlist-news-list').textContent"),/LATEST A NEWS/);
  await evaluate("testState.heldNews[0].resolve(testResponse(testNews('1','STALE A NEWS')));testState.heldNews[1].reject(new Error('STALE B ERROR'));void 0;");await flush();
  assert.match(await evaluate("document.getElementById('wishlist-news-list').textContent"),/LATEST A NEWS/);
  assert.doesNotMatch(await evaluate("document.getElementById('wishlist-news-list').textContent"),/STALE/);
  assert.equal(await evaluate("document.getElementById('wishlist-news-status').hidden"),true);
  await evaluate('testState.holdNews=false;void 0;');
  console.log('PASS: delayed A→B→A news results and stale errors cannot replace the current news');

  await evaluate("openWishlistPicker({items:[{symbol:'BBB',company:'Beta Limited'},{symbol:'CCC',company:'Gamma Limited'}],bulk:true,onSaved:result=>window.bulkSaved=result});void 0;");await flush();
  await click('#wishlist-picker-choices [data-wishlist-id="1"]');
  assert.deepEqual(await evaluate('testState.items["1"].map(item=>item.symbol).sort()'),['AAA','BBB','CCC']);
  assert.deepEqual(await evaluate('testState.items["2"].map(item=>item.symbol)'),['BBB']);
  assert.equal(await evaluate('bulkSaved.count'),2);
  assert.equal(await evaluate('bulkSaved.name'),'Long-term holdings');
  const bulkRequest = await evaluate('testState.requests.findLast(request=>request.url==="/api/wishlist/bulk")');
  assert.equal(bulkRequest.body.wishlist_id,'1');
  console.log('PASS: bulk picker scopes all matches to the chosen list');
  await page('Emulation.setDeviceMetricsOverride',{width:390,height:900,deviceScaleFactor:1,mobile:true});
  await evaluate("activateIntelligenceTab('wishlist');window.scrollTo(0,0);void 0;");
  await click('#wishlist-tabs [role="tab"]:first-child');
  const wishlistImage = await page('Page.captureScreenshot',{format:'png'});
  fs.writeFileSync(path.join(artifacts,'wishlist-mobile-390.png'),Buffer.from(wishlistImage.data,'base64'));
  await click('#fixture-heart');
  const pickerImage = await page('Page.captureScreenshot',{format:'png'});
  fs.writeFileSync(path.join(artifacts,'wishlist-picker-mobile-390.png'),Buffer.from(pickerImage.data,'base64'));
  await click('#wishlist-picker-close');
  console.log('PASS: captured populated Wishlist and picker screenshots at 390px');

  await click('#advanced-screener-open');
  await evaluate("advancedIndexSelect.value='wishlist';advancedIndexSelect.dispatchEvent(new Event('change'));void 0;");await flush();
  await evaluate("document.getElementById('advanced-wishlist-select').value='2';advancedCriteria.querySelector('.criterion-value').value='25';runAdvancedScreenerButton.click();void 0;");await flush();
  assert.deepEqual(await evaluate('testState.heldScan.map(request=>({id:request.id,symbol:request.symbol}))'),[{id:'2',symbol:'BBB'}]);
  assert.equal(await evaluate('runAdvancedScreenerButton.disabled && resetAdvancedScreenerButton.disabled'),true);
  await evaluate('runAdvancedScreenerButton.click();resetAdvancedScreenerButton.click();void 0;');await flush();
  assert.equal(await evaluate('testState.heldScan.length'),1);
  await evaluate("testState.heldScan[0].resolve(testResponse({...testState.heldScan[0].stock,metrics:{pe_ratio:10}}));void 0;");await flush();
  assert.equal(await evaluate('runAdvancedScreenerButton.disabled || resetAdvancedScreenerButton.disabled'),false);
  assert.deepEqual(await evaluate('latestAdvancedMatches.map(stock=>stock.symbol)'),['BBB']);
  await evaluate("testState.heldScan=[];document.getElementById('advanced-wishlist-select').value='1';runAdvancedScreenerButton.click();void 0;");await flush();
  assert.deepEqual(await evaluate('testState.heldScan.map(request=>request.id)'),['1','1','1']);
  assert.deepEqual(await evaluate('testState.heldScan.map(request=>request.symbol).sort()'),['AAA','BBB','CCC']);
  await evaluate("testState.heldScan[0].resolve(testResponse({...testState.heldScan[0].stock,metrics:{pe_ratio:10}}));void 0;");await flush();
  assert.equal(await evaluate('runAdvancedScreenerButton.disabled && resetAdvancedScreenerButton.disabled'),true);
  await evaluate("testState.heldScan.slice(1).forEach(request=>request.resolve(testResponse({...request.stock,metrics:{pe_ratio:10}})));void 0;");await flush();
  assert.equal(await evaluate('runAdvancedScreenerButton.disabled || resetAdvancedScreenerButton.disabled'),false);
  assert.deepEqual(await evaluate('latestAdvancedMatches.map(stock=>stock.symbol).sort()'),['AAA','BBB','CCC']);
  await click('#advanced-screener-close');
  console.log('PASS: screener reads only selected-list stocks, scopes every fetch, and keeps Run/Reset disabled until completion');
  await evaluate("testState.bulkRequestCount=0;window.largeBulkResult=null;openWishlistPicker({items:Array.from({length:501},(_,index)=>({symbol:'BULK'+String(index).padStart(4,'0'),company:'Bulk company '+index})),bulk:true,onSaved:result=>window.largeBulkResult=result});void 0;");await flush();
  await click('#wishlist-picker-choices [data-wishlist-id="3"]');
  assert.equal(await evaluate('testState.items["3"].length'),501);
  assert.equal(await evaluate('largeBulkResult.count'),501);
  assert.deepEqual(await evaluate('testState.requests.filter(request=>request.url==="/api/wishlist/bulk" && request.body.wishlist_id==="3").map(request=>request.body.items.length)'),[500,1]);
  console.log('PASS: saving 501 stocks sends batches of 500 and 1 and reports 501 confirmed saves');
  await evaluate("testState.bulkRequestCount=0;testState.failBulkNumber=2;window.retryBulkResult=null;openWishlistPicker({items:Array.from({length:501},(_,index)=>({symbol:'RETRY'+String(index).padStart(4,'0'),company:'Retry company '+index})),bulk:true,onSaved:result=>window.retryBulkResult=result});void 0;");await flush();
  await click('#wishlist-picker-choices [data-wishlist-id="4"]');
  assert.equal(await evaluate('testState.items["4"].length'),500);
  assert.equal(await evaluate('wishlistItemsById.get("4").size'),500);
  assert.equal(await evaluate('retryBulkResult'),null);
  assert.equal(await evaluate("document.getElementById('wishlist-picker').hidden"),false);
  assert.match(await evaluate("document.getElementById('wishlist-picker-error').textContent"),/Test second batch failed/);
  assert.equal(await evaluate('wishlistItems.has("RETRY0000")'),true);
  assert.equal(await evaluate('wishlistItems.has("RETRY0500")'),false);
  await click('#wishlist-picker-choices [data-wishlist-id="4"]');
  assert.equal(await evaluate('testState.items["4"].length'),501);
  assert.equal(await evaluate('retryBulkResult.count'),1);
  assert.equal(await evaluate("document.getElementById('wishlist-picker').hidden"),true);
  assert.deepEqual(await evaluate('testState.requests.filter(request=>request.url==="/api/wishlist/bulk" && request.body.wishlist_id==="4").map(request=>request.body.items.length)'),[500,1,1]);
  assert.equal(await evaluate('testState.items["3"].length'),501);
  assert.deepEqual(await evaluate('testState.items["2"].map(item=>item.symbol)'),['BBB']);
  console.log('PASS: second-batch failure reconciles 500 saved stocks; retry sends only the remaining stock');
  assert.deepEqual(await evaluate('testState.errors'),[], 'Unhandled browser errors');
  assert.deepEqual(await evaluate('testState.alerts'),[], 'Unexpected browser alerts');
  console.log('PASS: no unhandled browser errors or external application requests');
  await evaluate("activateIntelligenceTab('wishlist');const spacer=document.createElement('div');spacer.style.height='1400px';document.body.append(spacer);window.scrollTo(0,document.getElementById('wishlist-tabs').getBoundingClientRect().top+window.scrollY+60);void 0;");
  await flush();
  const scrollBefore = await evaluate('window.scrollY');
  await evaluate('renderWishlistTabs();void 0;');await flush();
  const scrollAfter = await evaluate('window.scrollY');
  assert.equal(scrollAfter,scrollBefore,'Refreshing wishlist tabs must not move page scroll');
  console.log('PASS: refreshing wishlist tabs preserves page scroll');
  const guestMarkup = authenticatedMarkup(template, false);
  const guestHtml = guestMarkup.replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi, '').replace(/<link[^>]+href=["']https?:[^>]*>/gi, '');
  const guestScript = [...guestMarkup.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)].find(match=>match[2].includes("const form = document.getElementById('search-form')"))[2];
  const guestTarget = await send('Target.createTarget', {url:'about:blank'});
  const guestSession = await send('Target.attachToTarget', {targetId:guestTarget.targetId,flatten:true});
  const guestPage = (method,params) => send(method,params,guestSession.sessionId);
  const guestEvaluate = async expression => {
    const response = await guestPage('Runtime.evaluate',{expression,awaitPromise:true,returnByValue:true});
    if(response.exceptionDetails)throw new Error(response.exceptionDetails.exception?.description || response.exceptionDetails.text);
    return response.result.value;
  };
  await guestPage('Page.enable');await guestPage('Network.enable');
  await guestPage('Network.setBlockedURLs',{urls:['http://*','https://*']});
  const guestFrame = await guestPage('Page.getFrameTree');
  await guestPage('Page.setDocumentContent',{frameId:guestFrame.frameTree.frame.id,html:guestHtml});
  await guestEvaluate(fixture);await guestEvaluate(wishlistScript);await guestEvaluate(guestScript);await guestEvaluate('testFlush()');
  await guestEvaluate("document.querySelector('[data-intelligence-tab=wishlist]').click();document.querySelector('[data-intelligence-tab=news]').click();const guestHeart=makeWishlistHeart('AAA','Alpha Limited');document.body.append(guestHeart);guestHeart.click();void 0;");await guestEvaluate('testFlush()');
  assert.equal(await guestEvaluate('currentUserAuthenticated'),false);
  assert.equal(await guestEvaluate("document.getElementById('auth-gate').hidden"),false);
  assert.equal(await guestEvaluate("document.getElementById('wishlist-picker').hidden"),true);
  assert.equal(await guestEvaluate('testState.requests.some(request=>request.url.startsWith("/api/wishlist"))'),false);
  assert.deepEqual(await guestEvaluate('testState.errors'),[]);
  console.log('PASS: guest tabs initialize; a heart opens sign-in without wishlist API requests');
  console.log('Screenshots and browser profile: ' + artifacts);
}

main().catch(error => { console.error(error); process.exitCode=1; }).finally(() => {
  for(const {timer} of pending.values())clearTimeout(timer);
  browser.kill();
});
