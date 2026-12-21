// Named wishlists are shared by every stock heart, screener and home tab.
const wishlistItems = new Map(); // Union: a filled global heart means saved in any list.
const wishlistItemsById = new Map();
let wishlists = [];
let wishlistLoaded = false;
let wishlistLoadPromise = null;
let wishlistLoadVersion = 0;
let activeWishlistId = '';
let activeWishlistNewsId = '';
let wishlistNewsRequestId = 0;
let wishlistPickerContext = null;
let wishlistPickerVersion = 0;
let wishlistPickerBusy = false;
let wishlistPickerTrigger = null;
let wishlistPreviousOverflow = '';

function wishlistElement(id) { return document.getElementById(id); }
function wishlistButton(text, className, action) {
  const button = Object.assign(document.createElement('button'), { type: 'button', textContent: text, className });
  button.addEventListener('click', action);
  return button;
}
function rebuildWishlistUnion() {
  wishlistItems.clear();
  wishlistItemsById.forEach((items) => items.forEach((item, symbol) => wishlistItems.set(symbol, item)));
  updateWishlistHearts();
}
function updateWishlistHeart(button) {
  const listId = button.dataset.wishlistId;
  const saved = (listId ? wishlistItemsById.get(listId) : wishlistItems)?.has(button.dataset.symbol) || false;
  button.classList.toggle('saved', saved);
  button.textContent = saved ? '♥' : '♡';
  button.setAttribute('aria-pressed', String(saved));
  const name = wishlists.find((list) => list.id === listId)?.name;
  const label = listId && saved ? `Remove ${button.dataset.symbol} from ${name || 'this wishlist'}`
    : `${saved ? 'Manage' : 'Save'} ${button.dataset.symbol} in your wishlists`;
  button.setAttribute('aria-label', label);
  button.title = label;
}
function updateWishlistHearts() {
  document.querySelectorAll('.wishlist-heart').forEach(updateWishlistHeart);
}
async function loadWishlist(force = false) {
  if (!currentUserAuthenticated) return;
  if (!force && wishlistLoadPromise) return wishlistLoadPromise;
  if (!force && wishlistLoaded) return;
  const version = ++wishlistLoadVersion;
  const pending = (async () => {
    const response = await fetch('/api/wishlists');
    const data = await readJson(response);
    if (!response.ok) throw new Error(data.error || 'Unable to load wishlists.');
    const lists = data.wishlists || [];
    const entries = await Promise.all(lists.map(async (list) => {
      const result = await fetch(`/api/wishlist?wishlist_id=${encodeURIComponent(list.id)}`);
      const body = await readJson(result);
      if (!result.ok) throw new Error(body.error || 'Unable to load saved stocks.');
      return [list.id, new Map((body.items || []).map((item) => [item.symbol, item]))];
    }));
    if (version !== wishlistLoadVersion) return;
    wishlists = lists;
    wishlistItemsById.clear();
    entries.forEach(([id, items]) => wishlistItemsById.set(id, items));
    if (!lists.some((list) => list.id === activeWishlistId)) activeWishlistId = lists[0]?.id || '';
    if (!lists.some((list) => list.id === activeWishlistNewsId)) activeWishlistNewsId = lists[0]?.id || '';
    wishlistLoaded = true;
    rebuildWishlistUnion();
    renderWishlistTabs();
  })();
  wishlistLoadPromise = pending;
  try { await pending; }
  catch (error) { if (version === wishlistLoadVersion) throw error; }
  finally { if (wishlistLoadPromise === pending) wishlistLoadPromise = null; }
}
function renderWishlistTabs() {
  [['wishlist-tabs', activeWishlistId, false], ['wishlist-news-tabs', activeWishlistNewsId, true]].forEach(([id, selected, news]) => {
    const container = wishlistElement(id);
    if (!container) return;
    container.replaceChildren();
    const tabs = Object.assign(document.createElement('div'), { className: 'wishlist-subtabs' });
    tabs.setAttribute('role', 'tablist');
    tabs.setAttribute('aria-label', news ? 'Choose a wishlist for news' : 'Choose a wishlist');
    wishlists.forEach((list) => {
      const button = wishlistButton(list.name, 'wishlist-subtab', () => {
        if (news) { activeWishlistNewsId = list.id; renderWishlistTabs(); loadWishlistNews(); }
        else { activeWishlistId = list.id; renderWishlistTabs(); renderWishlist(); }
      });
      button.setAttribute('role', 'tab');
      button.setAttribute('aria-selected', String(list.id === selected));
      button.setAttribute('aria-controls', news ? 'wishlist-news-list' : 'wishlist-list');
      button.tabIndex = list.id === selected ? 0 : -1;
      button.title = list.name;
      button.addEventListener('keydown', (event) => {
        const keys = ['ArrowLeft', 'ArrowRight', 'Home', 'End'];
        if (!keys.includes(event.key)) return;
        event.preventDefault();
        const index = wishlists.indexOf(list);
        const target = event.key === 'Home' ? 0 : event.key === 'End' ? wishlists.length - 1
          : (index + (event.key === 'ArrowRight' ? 1 : -1) + wishlists.length) % wishlists.length;
        if (news) { activeWishlistNewsId = wishlists[target].id; loadWishlistNews(); }
        else { activeWishlistId = wishlists[target].id; renderWishlist(); }
        renderWishlistTabs();
        container.querySelectorAll('[role="tab"]')[target]?.focus({ preventScroll: true });
      });
      tabs.append(button);
    });
    const create = wishlistButton(wishlists.length ? '+' : '+ Create wishlist', 'wishlist-create-button', (event) => openWishlistPicker({}, event.currentTarget));
    create.disabled = wishlists.length >= 5;
    create.title = create.disabled ? 'You have reached the limit of 5 wishlists' : 'Create wishlist (up to 5)';
    create.setAttribute('aria-label', create.title);
    container.append(tabs, create);
    const activeTab = tabs.querySelector('[aria-selected="true"]');
    if (activeTab && tabs.clientWidth) {
      tabs.scrollLeft = Math.max(0, activeTab.offsetLeft - tabs.offsetLeft + activeTab.offsetWidth - tabs.clientWidth);
    }
  });
  updateAdvancedWishlistSelector();
}
function updateAdvancedWishlistSelector() {
  const field = wishlistElement('advanced-wishlist-field');
  const select = wishlistElement('advanced-wishlist-select');
  if (!field || !select) return;
  field.hidden = advancedIndexSelect.value !== 'wishlist';
  const previous = select.value;
  select.replaceChildren(...wishlists.map((list) => Object.assign(document.createElement('option'), { value: list.id, textContent: list.name })));
  if (!wishlists.length) select.append(Object.assign(document.createElement('option'), { value: '', textContent: 'Create a wishlist first' }));
  select.value = wishlists.some((list) => list.id === previous) ? previous : activeWishlistId;
}
function makeWishlistHeart(symbol, company = symbol, listId = '') {
  const normalizedSymbol = String(symbol).toUpperCase();
  const button = wishlistButton('♡', 'wishlist-heart', (event) => {
    event.preventDefault();
    event.stopPropagation();
    // The picker makes the target explicit, including removal from a saved list.
    openWishlistPicker({ items: [{ symbol: normalizedSymbol, company: company || normalizedSymbol }], preferredId: listId }, button);
  });
  button.dataset.symbol = normalizedSymbol;
  if (listId) button.dataset.wishlistId = listId;
  updateWishlistHeart(button);
  return button;
}
function renderWishlist() {
  if (!wishlistList) return;
  stopCalendarMarquees(wishlistCard);
  wishlistList.replaceChildren();
  const items = [...(wishlistItemsById.get(activeWishlistId)?.values() || [])]
    .sort((a, b) => (a.company || a.symbol).localeCompare(b.company || b.symbol));
  if (!items.length) {
    wishlistList.append(Object.assign(document.createElement('div'), { className: 'wishlist-empty', textContent: wishlists.length
      ? 'This wishlist is empty. Use a stock’s heart to add it here.'
      : 'Your space for stocks worth following. Use + to create your first wishlist, or tap a stock’s heart.' }));
    return;
  }
  items.forEach((item) => {
    const row = Object.assign(document.createElement('article'), { className: 'wishlist-item' });
    const company = Object.assign(document.createElement('div'), { className: 'wishlist-company', textContent: item.company || item.symbol });
    company.append(Object.assign(document.createElement('span'), { textContent: item.symbol }));
    const details = wishlistButton('More details →', 'screening-details-button', () => openFeatureStockDetails(item.symbol, 'wishlist'));
    row.append(company, makeWishlistHeart(item.symbol, item.company, activeWishlistId), details);
    wishlistList.append(row);
  });
  showPersistentScrollIndicator(wishlistList);
}
async function openWishlist() {
  activateIntelligenceTab('wishlist');
  if (!currentUserAuthenticated || !wishlistList) return;
  wishlistList.replaceChildren(Object.assign(document.createElement('div'), { className: 'wishlist-empty', textContent: 'Loading your wishlists…' }));
  try { await loadWishlist(true); renderWishlist(); }
  catch (error) {
    wishlistList.replaceChildren(Object.assign(document.createElement('div'), { className: 'wishlist-empty', textContent: error.message }));
  }
}
function setWishlistPickerBusy(busy) {
  wishlistPickerBusy = busy;
  wishlistElement('wishlist-picker').setAttribute('aria-busy', String(busy));
  wishlistElement('wishlist-picker').querySelectorAll('button, input').forEach((control) => {
    control.disabled = busy || control.dataset.unavailable === 'true';
  });
}
function closeWishlistPicker() {
  if (wishlistPickerBusy) return;
  ++wishlistPickerVersion;
  wishlistElement('wishlist-picker').hidden = true;
  wishlistPickerContext = null;
  document.body.style.overflow = wishlistPreviousOverflow;
  if (wishlistPickerTrigger?.isConnected) wishlistPickerTrigger.focus({ preventScroll: true });
}
function renderWishlistPicker() {
  const context = wishlistPickerContext;
  const choices = wishlistElement('wishlist-picker-choices');
  choices.replaceChildren();
  const items = context?.items || [];
  wishlists.forEach((list) => {
    const saved = wishlistItemsById.get(list.id) || new Map();
    const allSaved = items.length > 0 && items.every((item) => saved.has(item.symbol));
    const remove = !context.bulk && items.length === 1 && allSaved;
    const button = wishlistButton('', 'wishlist-picker-option', () => saveToWishlist(list.id));
    button.dataset.wishlistId = list.id;
    const label = Object.assign(document.createElement('span'), { className: 'wishlist-picker-name', textContent: list.name });
    label.append(Object.assign(document.createElement('small'), { textContent: `${saved.size} stock${saved.size === 1 ? '' : 's'}` }));
    button.append(label, Object.assign(document.createElement('span'), { className: 'wishlist-picker-action', textContent: remove ? '♥ Remove' : allSaved ? '✓ Added' : '♡ Add here' }));
    button.dataset.unavailable = String(!items.length || (context.bulk && allSaved));
    button.disabled = button.dataset.unavailable === 'true';
    choices.append(button);
  });
  choices.hidden = !items.length;
  const create = wishlistElement('wishlist-picker-new');
  create.hidden = wishlists.length === 0 || !items.length;
  create.dataset.unavailable = String(wishlists.length >= 5);
  create.disabled = wishlists.length >= 5;
  create.textContent = wishlists.length >= 5 ? '5 of 5 wishlists created' : '+ Create a new wishlist';
  const form = wishlistElement('wishlist-create-form');
  form.hidden = wishlists.length > 0 && items.length > 0;
  wishlistElement('wishlist-create-submit').textContent = items.length ? 'Create & add' : 'Create wishlist';
  wishlistElement('wishlist-picker-hint').textContent = items.length
    ? 'Choose a wishlist. A stock can be saved in more than one.' : 'Create up to 5 lists to organise stocks your way.';
}
async function openWishlistPicker(context = {}, trigger = document.activeElement) {
  if (!currentUserAuthenticated) {
    showAuthGate({ title: 'Save stocks to your wishlist', message: 'Sign in or create a free account to keep your saved stocks available across devices.' });
    return;
  }
  if (!wishlistElement('wishlist-picker').hidden) return;
  const version = ++wishlistPickerVersion;
  wishlistPickerContext = { ...context, items: (context.items || []).map(({ symbol, company }) => ({ symbol, company })) };
  wishlistPickerTrigger = trigger;
  wishlistPreviousOverflow = document.body.style.overflow;
  document.body.style.overflow = 'hidden';
  wishlistElement('wishlist-picker').hidden = false;
  wishlistElement('wishlist-picker-title').textContent = context.items?.length
    ? context.bulk ? `Save ${context.items.length} stocks` : `Save ${context.items[0].symbol}` : 'Create wishlist';
  wishlistElement('wishlist-picker-error').textContent = '';
  wishlistElement('wishlist-picker-hint').textContent = 'Loading your wishlists…';
  wishlistElement('wishlist-picker-choices').replaceChildren();
  wishlistElement('wishlist-create-form').hidden = true;
  wishlistElement('wishlist-picker-new').hidden = true;
  wishlistElement('wishlist-name').value = '';
  wishlistElement('wishlist-picker-close').focus({ preventScroll: true });
  try {
    await loadWishlist(true);
    if (version !== wishlistPickerVersion) return;
    renderWishlistPicker();
    if (!wishlists.length || !context.items?.length) wishlistElement('wishlist-name').focus({ preventScroll: true });
    else {
      const choices = [...wishlistElement('wishlist-picker-choices').children];
      (choices.find((choice) => choice.dataset.wishlistId === context.preferredId) || choices[0])?.focus({ preventScroll: true });
    }
  } catch (error) {
    if (version === wishlistPickerVersion) wishlistElement('wishlist-picker-error').textContent = error.message;
  }
}
async function saveToWishlist(listId, creating = false) {
  if (wishlistPickerBusy && !creating) return;
  const context = wishlistPickerContext;
  const items = context.items || [];
  const saved = wishlistItemsById.get(listId) || new Map();
  const remove = !context.bulk && items.length === 1 && saved.has(items[0].symbol);
  const unsaved = items.filter((item) => !saved.has(item.symbol));
  setWishlistPickerBusy(true);
  wishlistElement('wishlist-picker-error').textContent = '';
  // A GET already in flight must not replace newly saved membership.
  ++wishlistLoadVersion;
  wishlistLoadPromise = null;
  let confirmedCount = 0;
  try {
    if (items.length && (remove || unsaved.length)) {
      const endpoint = remove ? `/api/wishlist/${encodeURIComponent(items[0].symbol)}?wishlist_id=${encodeURIComponent(listId)}`
        : context.bulk ? '/api/wishlist/bulk' : '/api/wishlist';
      // A wishlist can contain stocks from several universes. Save every match,
      // while keeping each request within the API's 500-item batch limit.
      const batches = context.bulk ? Array.from({ length: Math.ceil(unsaved.length / 500) }, (_, index) => unsaved.slice(index * 500, (index + 1) * 500)) : [items];
      for (const batch of batches) {
        const response = await fetch(endpoint, {
          method: remove ? 'DELETE' : 'POST', headers: { 'Content-Type': 'application/json' },
          body: remove ? undefined : JSON.stringify(context.bulk
            ? { wishlist_id: listId, items: batch } : { wishlist_id: listId, ...items[0] }),
        });
        const data = await readJson(response);
        if (!response.ok) throw new Error(data.error || 'Unable to update wishlist.');
        if (remove) saved.delete(items[0].symbol);
        else {
          const confirmed = context.bulk ? data.items : [data.item];
          if (!Array.isArray(confirmed) || confirmed.some((item) => !item?.symbol)) throw new Error('Unable to confirm saved stocks. Please reload your wishlist.');
          confirmed.forEach((item) => saved.set(item.symbol, item));
          confirmedCount += confirmed.length;
          if (confirmed.length !== batch.length) throw new Error('Some stocks were not saved. Please retry to add the remaining stocks.');
        }
        wishlistItemsById.set(listId, saved);
      }
    }
    wishlistLoaded = true;
    rebuildWishlistUnion();
    renderWishlistTabs();
    if (!wishlistCard.hidden) renderWishlist();
    loadWishlistNews();
    const name = wishlists.find((list) => list.id === listId)?.name || 'wishlist';
    context.onSaved?.({ count: confirmedCount, name, removed: remove });
    setWishlistPickerBusy(false);
    closeWishlistPicker();
  } catch (error) {
    // Batch writes can partially succeed, or a response can be lost. Reconcile
    // before offering a retry so already-saved stocks are not misrepresented.
    try { await loadWishlist(true); } catch (_refreshError) { wishlistLoaded = false; }
    rebuildWishlistUnion();
    renderWishlistTabs();
    if (!wishlistCard.hidden) renderWishlist();
    loadWishlistNews();
    renderWishlistPicker();
    wishlistElement('wishlist-picker-error').textContent = error.message + (context.bulk ? ' Some stocks may already be saved; retry to add any remaining stocks.' : '');
  } finally { setWishlistPickerBusy(false); }
}
async function createWishlistFromPicker(event) {
  event.preventDefault();
  if (wishlistPickerBusy) return;
  const name = wishlistElement('wishlist-name').value.trim();
  const errorElement = wishlistElement('wishlist-picker-error');
  if (!name || name.length > 40) { errorElement.textContent = 'Enter a wishlist name (1–40 characters).'; return; }
  if (wishlists.some((list) => list.name.toLocaleLowerCase() === name.toLocaleLowerCase())) {
    errorElement.textContent = 'A wishlist with this name already exists.'; return;
  }
  if (wishlists.length >= 5) { errorElement.textContent = 'You can create up to 5 wishlists.'; return; }
  setWishlistPickerBusy(true);
  errorElement.textContent = '';
  ++wishlistLoadVersion;
  wishlistLoadPromise = null;
  try {
    const response = await fetch('/api/wishlists', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name }) });
    const data = await readJson(response);
    if (!response.ok) throw new Error(data.error || 'Unable to create wishlist.');
    wishlists.push(data.wishlist);
    wishlistItemsById.set(data.wishlist.id, new Map());
    activeWishlistId = data.wishlist.id;
    if (!activeWishlistNewsId) activeWishlistNewsId = data.wishlist.id;
    renderWishlistTabs();
    if (!wishlistCard.hidden) renderWishlist();
    await saveToWishlist(data.wishlist.id, true);
  } catch (error) { errorElement.textContent = error.message; }
  finally { setWishlistPickerBusy(false); }
}
async function loadWishlistNews() {
  if (!wishlistNewsCard || !currentUserAuthenticated) return;
  const requestId = ++wishlistNewsRequestId;
  stopCalendarMarquees(wishlistNewsCard);
  wishlistNewsList.hidden = true;
  wishlistNewsList.replaceChildren();
  wishlistNewsCount.hidden = true;
  wishlistNewsStatus.hidden = false;
  wishlistNewsStatus.textContent = 'Loading news for this wishlist…';
  try {
    await loadWishlist();
    if (requestId !== wishlistNewsRequestId) return;
    const listId = activeWishlistNewsId;
    if (!listId) { wishlistNewsStatus.textContent = 'Create a wishlist and add stocks to see their news here.'; return; }
    if (!wishlistItemsById.get(listId)?.size) { wishlistNewsStatus.textContent = 'Add stocks to this wishlist to see related news.'; return; }
    const response = await fetch(`/api/wishlist/news?wishlist_id=${encodeURIComponent(listId)}`);
    const data = await readJson(response);
    if (requestId !== wishlistNewsRequestId || listId !== activeWishlistNewsId) return;
    if (!response.ok) throw new Error(data.error || 'Wishlist news is temporarily unavailable.');
    renderWishlistNews(data);
  } catch (error) {
    if (requestId !== wishlistNewsRequestId) return;
    wishlistNewsStatus.textContent = error.message;
  }
}
