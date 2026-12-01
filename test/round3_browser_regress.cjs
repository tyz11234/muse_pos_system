const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const app = fs.readFileSync(path.join(__dirname, '../site/assets/app.js'), 'utf8');
const sharedStorage = new Map();
function storage(data) {
  return {
    getItem(key) { return data.get(key) ?? null; },
    setItem(key, value) { data.set(key, value); },
    removeItem(key) { data.delete(key); },
  };
}
function newTab(ownStorage = new Map()) {
  const elements = new Map();
  const tab = vm.createContext({
    location: { pathname: '/' },
    window: {},
    confirm: () => true,
    localStorage: storage(sharedStorage),
    sessionStorage: storage(ownStorage),
    document: {
      addEventListener() {},
      querySelectorAll() { return []; },
      getElementById(id) {
        if (!elements.has(id)) elements.set(id, { value: '', dataset: {},
          classList: { contains: () => false } });
        return elements.get(id);
      },
    },
  });
  vm.runInContext(app, tab);
  vm.runInContext("session = {user: {username: 'staff'}};", tab);
  return tab;
}

async function run() {
  const firstStorage = new Map();
  const secondStorage = new Map();
  const first = newTab(firstStorage);
  const second = newTab(secondStorage);
  vm.runInContext("pendingRequest('checkout', {client_ref: 'first-tab'});", first);
  vm.runInContext("pendingRequest('checkout', {client_ref: 'second-tab'});", second);
  assert.equal(vm.runInContext("pendingRequest('checkout').client_ref", newTab(firstStorage)), 'first-tab');
  vm.runInContext("pendingRequest('checkout', null);", first);
  assert.equal(vm.runInContext("pendingRequest('checkout').client_ref", newTab(secondStorage)), 'second-tab');
  sharedStorage.set('pos2_pending:staff:purchase', '{"client_ref":"legacy-tab"}');
  assert.equal(vm.runInContext("pendingRequest('purchase').client_ref", first), 'legacy-tab');
  assert.equal(vm.runInContext("pendingRequest('purchase')", second), null);

  await vm.runInContext(`(async () => {
    uiChoose = async () => 'manual';
    uiPrompt = async () => ' BANK-REVIEW ';
    api = () => {throw new Error('Unexpected bank request');};
    globalThis.manual = await verifyBankPayment(1000);
  })()`, second);
  assert.equal(second.manual.ref, 'BANK-REVIEW');
  assert.equal(second.manual.manual, true);

  const till = newTab();
  await vm.runInContext(`(async () => {
    const refs = [];
    let finish;
    let attempts = 0;
    api = async (_path, options) => {
      refs.push(JSON.parse(options.body).client_ref);
      attempts += 1;
      if (attempts === 1) {
        await new Promise(resolve => {finish = resolve;});
        throw new Error('Lost first response');
      }
      return {hold_no: 'H-TEST'};
    };
    toast = renderCart = loadHeldCount = () => {};
    cart.set(1, {p: {id:1, name:'Test product', price_cents:1000}, qty:1});
    const firstRequest = holdCart();
    await holdCart();
    finish();
    await firstRequest;
    await holdCart();
    globalThis.holdResult = {refs, cartSize:cart.size, pending:pendingHold};
  })()`, till);
  assert.equal(till.holdResult.refs.length, 2);
  assert.equal(till.holdResult.refs[0], till.holdResult.refs[1]);
  assert.equal(till.holdResult.cartSize, 0);
  assert.equal(till.holdResult.pending, null);
  console.log('Tab isolation, pending recovery, manual bank reference, and held-order retries passed.');
}

run().catch(error => { console.error(error); process.exitCode = 1; });
