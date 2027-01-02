// 身份与错误提示模块边界回归：heritage-api 不得覆盖 core/auth.js 的全局身份函数。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

const root = path.resolve(__dirname, '../../..');
const heritageApiSource = fs.readFileSync(
  path.join(root, 'frontend/js/api/heritage-api.js'), 'utf8');

test('heritage-api keeps implementation private and returns the user object', async () => {
  const windowObject = {
    checkBackendAuth: async () => ({ id: 42, username: 'member', email: 'm@example.com' }),
    API: {
      heritage: {
        getAllItems: async () => ({ results: [] }),
        getItemDetail: async () => ({}),
        getCategories: async () => [],
        getLevels: async () => [],
        getRegions: async () => [],
        addFavorite: async () => ({}),
        removeFavorite: async () => ({}),
        checkFavoriteStatus: async () => ({ is_favorited: false }),
        getUserCollections: async () => [],
      },
    },
  };
  const context = vm.createContext({
    window: windowObject,
    console: { log() {}, warn() {}, error() {} },
    fetch: async () => ({ ok: true, json: async () => ({}) }),
    document: { querySelectorAll: () => [] },
  });
  vm.runInContext(heritageApiSource, context);
  assert.equal(typeof context.getCurrentUser, 'undefined', 'no global getCurrentUser override');
  assert.equal(typeof windowObject.getCurrentUser, 'undefined');
  assert.equal(await windowObject.heritageAPI.isUserLoggedIn(), true);
  assert.equal(await windowObject.heritageAPI.getCurrentUserId(), 42);
});

test('core auth exposes the object-returning session API', async () => {
  const source = fs.readFileSync(path.join(root, 'frontend/js/core/auth.js'), 'utf8');
  const user = { id: 7, username: 'owner' };
  const windowObject = {};
  const context = vm.createContext({
    window: windowObject,
    document: {
      documentElement: { style: { setProperty() {} } },
      dispatchEvent() {},
      addEventListener() {},
      querySelector: () => null,
      cookie: '',
    },
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    sessionStorage: { length: 0 },
    fetch: async () => ({ ok: true, json: async () => user }),
    CustomEvent: class {
      constructor(type, init) { this.type = type; this.detail = init && init.detail; }
    },
    console: { log() {}, warn() {}, error() {} },
  });
  vm.runInContext(source, context);
  const current = await windowObject.getCurrentUser();
  assert.equal(current.id, 7);
  assert.equal(current.username, 'owner');
});

test('header follows session changes and clears the previous avatar on sign-out', async () => {
  const vars = new Map();
  const icon = {
    classList: { toggle(key, value) { icon[key] = value; } },
    setAttribute(key, value) { this[key] = value; },
  };
  let user = { id: 7, username: 'owner' };
  let avatar = '';
  const context = vm.createContext({
    window: { location: { origin: 'https://localhost' } },
    document: {
      documentElement: { style: { setProperty: (key, value) => vars.set(key, value) } },
      querySelector: () => icon, addEventListener() {}, dispatchEvent() {},
    },
    CustomEvent: class {},
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    fetch: async url => ({
      ok: Boolean(user),
      json: async () => url === '/api/auth/user/' ? user : { profile: { avatar } },
    }),
  });
  vm.runInContext(fs.readFileSync(path.join(root, 'frontend/js/core/auth.js'), 'utf8'), context);
  await context.window.updateUserIcon();
  assert.equal(icon.href, '/pages/profile.html');
  assert.equal(icon['is-signed-in'], true);
  assert.equal(vars.get('--ph-user-initial'), '"O"');
  avatar = '/media/user_avatars/example.jpg';
  await context.window.updateUserIcon();
  assert.ok(vars.get('--ph-user-avatar').includes(avatar));
  assert.equal(vars.get('--ph-user-initial'), '""');
  user = null;
  await context.window.updateUserIcon();
  assert.equal(icon.href, '/pages/login.html');
  assert.equal(icon['aria-label'], '登录/注册');
  assert.equal(icon['is-signed-in'], false);
  assert.equal(vars.get('--ph-user-avatar'), 'none');
  assert.equal(vars.get('--ph-user-initial'), '""');
});
