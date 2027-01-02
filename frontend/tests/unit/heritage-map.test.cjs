const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function element() {
    const classes = new Set();
    return {
        children: [],
        dataset: new Proxy({}, { set(target, key, value) { target[key] = String(value); return true; } }),
        attributes: {}, hidden: true, handlers: {},
        innerHTML: '', textContent: '',
        classList: {
            add(name) { classes.add(name); },
            remove(name) { classes.delete(name); },
            toggle(name, picked) { picked ? classes.add(name) : classes.delete(name); },
            contains(name) { return classes.has(name); }
        },
        appendChild(child) {
            this.children.push(child);
            child.parentElement = this;
        },
        setAttribute(name, value) { this.attributes[name] = value; },
        getAttribute(name) { return this.attributes[name]; },
        addEventListener(name, handler) { this.handlers[name] = handler; },
        querySelector() { return null; },
        scrollIntoView() {},
    };
}

function surface() {
    const list = element();
    const count = element();
    const preview = element();
    const content = element();
    const sidebar = element();
    const stage = element();
    const toggle = element();
    const close = element();
    const sidebarContent = element();
    const viewport = { matches: false, addEventListener(name, handler) { this.change = handler; } };
    preview.querySelector = () => content;
    const selectors = {
        '.project-count': count, '.map-sidebar': sidebar, '.map-stage': stage,
        '.sidebar-toggle': toggle, '.preview-close': close, '.sidebar-content': sidebarContent,
    };
    const moves = [];
    const context = {
        console: { log() {}, error() {}, warn() {} },
        matchMedia: () => viewport,
        document: {
            querySelector: selector => selectors[selector],
            querySelectorAll: () => list.children,
            getElementById: id => id === 'heritage-preview' ? preview : list,
            createElement: () => element(),
        },
        BMap: { Point: class { constructor(lng, lat) { this.lng = lng; this.lat = lat; } } },
        map: {
            panTo() { throw new Error('Animated pan must not be cancelled by a separate zoom'); },
            centerAndZoom(point, zoom) { moves.push({ ...point, zoom }); },
        },
        HeritageFilters: {},
        heritageImages: { getMainImageUrl: item => item.main_image_url || '/static/common/default-heritage.jpg' },
        MapCore: { preview(item) { moves.push(item.id); context.showHeritagePreview(item); } },
    };
    context.window = context;
    vm.runInNewContext(fs.readFileSync(path.join(__dirname,
        '../../js/pages/heritage/heritage-map-sidebar.js'), 'utf8'), context);
    return { context, list, count, preview, content, stage, sidebarContent, viewport, moves };
}

const item = { id: 19, name: '凤翔木版年画', level: '国家级', category: '传统美术',
    region: '宝鸡市', lat: 34.521, lng: 107.401 };

test('map list click delegates the stable project identity and opens details outside the desktop list', () => {
    const page = surface();
    page.context.updateFilteredProjectList([item]);
    const row = page.list.children[0];
    row.handlers.click.call(row);
    assert.deepEqual(page.moves, [19]);
    assert.equal(page.preview.parentElement, page.stage);
    assert.equal(page.preview.hidden, false);
    assert.equal(row.attributes['aria-pressed'], 'true');
    assert.ok(page.content.innerHTML.includes('凤翔木版年画'));
});

test('map favorites keep their text and pressed state after a successful request', async () => {
    const { context } = surface();
    const button = element();
    button.dataset.id = item.id;
    context.document.querySelectorAll = () => [button];
    const requests = [];
    context.API = { heritage: {
        checkFavoriteStatus: async id => { requests.push(['check', id]); return { is_favorited: false }; },
        addFavorite: async id => requests.push(['add', id]),
        removeFavorite: async id => requests.push(['remove', id])
    } };
    context.checkLoginStatus = async () => true;
    context.showToast = () => {};
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../../js/api/heritage-api.js'), 'utf8'), context);
    await context.bindFavorite(button, item.id);
    await button.onclick();
    assert.equal(button.textContent, '已收藏');
    assert.equal(button.attributes['aria-pressed'], 'true');
    assert.equal(button.classList.contains('collected'), true);
    await button.onclick();
    assert.equal(button.textContent, '收藏');
    assert.equal(button.attributes['aria-pressed'], 'false');
    assert.deepEqual(requests, [['check', item.id], ['add', item.id], ['remove', item.id]]);
});

test('map zero results resets count, hides stale details, and escapes heritage text', () => {
    const page = surface();
    page.context.updateFilteredProjectList([{ ...item, name: '<img src=x onerror=alert(1)>' }]);
    assert.ok(page.list.children[0].innerHTML.includes('&lt;img'));
    assert.ok(page.list.children[0].innerHTML.includes('国家级'));
    assert.ok(page.list.children[0].innerHTML.includes('暂无地点'));
    assert.doesNotMatch(page.list.children[0].innerHTML, /★/);
    page.context.showHeritagePreview(item);
    page.context.updateFilteredProjectList([]);
    assert.equal(page.count.textContent, '0 项');
    assert.equal(page.preview.hidden, true);
});

test('map details use one element when crossing the mobile breakpoint', () => {
    const page = surface();
    page.context.showHeritagePreview(item);
    page.viewport.matches = true;
    page.viewport.change();
    assert.equal(page.preview.parentElement, page.sidebarContent);
    page.viewport.matches = false;
    page.viewport.change();
    assert.equal(page.preview.parentElement, page.stage);
    assert.equal(page.preview.hidden, false);
});

test('selecting the same point on mobile reopens a collapsed preview', () => {
    const page = surface();
    page.viewport.matches = true;
    page.viewport.change();
    const toggle = page.context.document.querySelector('.sidebar-toggle');
    page.context.showHeritagePreview(item);
    toggle.handlers.click.call(toggle);
    assert.equal(toggle.getAttribute('aria-expanded'), 'false');
    page.context.showHeritagePreview(item);
    assert.equal(toggle.getAttribute('aria-expanded'), 'true');
});

function mapHarness(expanded = false) {
    const overlays = new Set();
    const moves = [];
    const map = {
        addOverlay(overlay) { overlays.add(overlay); },
        removeOverlay(overlay) { overlays.delete(overlay); },
        centerAndZoom(point, zoom) { moves.push({ lng: point.lng, lat: point.lat, zoom }); },
    };
    class Marker {
        constructor(point) { this.point = point; this.events = {}; }
        getPosition() { return this.point; }
        setIcon(icon) { this.icon = icon; }
        setTitle(title) { this.title = title; }
        addEventListener(name, handler) { this.events[name] = handler; }
    }
    class Label {
        constructor(content, options) { this.content = content; this.position = options.position; }
        setStyle() {}
    }
    const context = {
        testMap: map,
        console: { log() {}, warn() {}, error() {} },
        addEventListener() {},
        document: {
            addEventListener() {},
            getElementById: () => ({ checked: expanded }),
            createElement() {
                return { textContent: '', get outerHTML() { return `<span>${this.textContent}</span>`; } };
            },
        },
        BMap: {
            Marker, Label,
            Point: class { constructor(lng, lat) { this.lng = lng; this.lat = lat; } },
            Size: class { constructor(w, h) { this.width = w; this.height = h; } },
            Icon: class {},
        },
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(fs.readFileSync(path.join(__dirname,
        '../../js/pages/heritage/heritage-map.js'), 'utf8'), context);
    vm.runInContext('map = testMap', context);
    return { context, moves, overlays, Label };
}

function point(item, overview = true) {
    return { project_id: item.id, lng: item.lng, lat: item.lat, name: item.name,
        crs: 'BD09', precision: '场所', overview };
}

const itemOne = item;

test('map core locates successive project identities and recreates hover labels after every switch', () => {
    const { context, moves, overlays, Label } = mapHarness();
    const other = { ...itemOne, id: 17, name: '合阳提线木偶戏', lng: 110.148, lat: 35.237 };
    const [item, second] = context.joinMapProjects({
        projects: [itemOne, other], points: [point(itemOne), point(other)],
    });
    context.MapCore.addMarkers([item, second]);
    for (const project of [item, second, item, second]) {
        assert.equal(context.MapCore.selectProject({ ...project, id: String(project.id) }), true);
        assert.deepEqual(moves.at(-1), { lng: project.lng, lat: project.lat, zoom: 14 });
        const labels = [...overlays].filter(overlay => overlay instanceof Label);
        assert.equal(labels.length, 1);
        assert.ok(labels[0].content.includes(project.name));
    }
    const marker = context.MapCore.getMarkers()[0];
    for (let attempt = 0; attempt < 3; attempt++) {
        marker.events.mouseover.call(marker);
        assert.ok([...overlays].find(overlay => overlay instanceof Label).content.includes(item.name));
        marker.events.mouseout.call(marker);
        assert.ok([...overlays].find(overlay => overlay instanceof Label).content.includes(second.name));
    }
    const priorMoves = moves.length;
    assert.equal(context.MapCore.selectProject({ id: 'missing' }), false);
    assert.equal(moves.length, priorMoves);
});


test('map converts the declared coordinate system once and rejects invalid positions', () => {
    const { context } = mapHarness();
    const location = { lng: 108.95, lat: 34.27, crs: 'WGS84' };
    const converted = context.displayPoint(location);
    assert.ok(Math.abs(converted.lng - 108.9612) < .0004, converted.lng);
    assert.ok(Math.abs(converted.lat - 34.2746) < .0004, converted.lat);
    assert.deepEqual({ ...context.displayPoint({ ...converted, crs: 'BD09' }) }, { ...converted });
    assert.equal(location.lng, 108.95);
    for (const invalid of [{ crs: '' }, { lng: 0 }, { lat: null }, { lat: 108.95, lng: 34.27 }]) {
        assert.equal(context.displayPoint({ ...location, ...invalid }), null);
    }
});

test('map groups shared coordinates and preserves secondary locations and unlocated projects', () => {
    const { context, moves, overlays, Label } = mapHarness(true);
    const secondary = { ...item, lng: 109 };
    const neighbor = { ...item, id: 26 };
    const data = context.joinMapProjects({
        projects: [item, neighbor, { ...item, id: 55 }],
        points: [point(secondary, false), point(item), point(neighbor), point(item)],
    });
    context.MapCore.addMarkers(data);
    assert.equal(data.length, 3);
    assert.equal(data[0].points.length, 2);
    assert.equal(context.MapCore.getMarkers().length, 2);
    assert.equal(context.MapCore.getMarkers()[0].entries.length, 2);
    assert.equal(context.MapCore.selectProject(data[0], 1), true);
    assert.equal(moves.at(-1).lng, 109);
    assert.equal(context.MapCore.selectProject(data[1]), true);
    assert.equal(moves.at(-1).lng, item.lng);
    assert.equal(context.MapCore.selectProject(data[2]), false);
    assert.equal(context.MapCore.getMarkers().some(marker => marker.isHighlighted), false);
    assert.equal([...overlays].some(overlay => overlay instanceof Label), false);
    assert.equal(moves.length, 2);
    context.MapCore.addMarkers([data[1]]);
    assert.equal(context.MapCore.getMarkers().length, 1);
});

test('map filter uses all recognition levels and region membership, not the main badge', () => {
    const values = { level: '省级', category: 'wood', region: 'baoji' };
    const context = {
        document: { getElementById: id => ({ value: values[id.split('-')[1]], dataset: {} }) },
        MapCore: { clearSelection() {}, addMarkers(list) { assert.equal(list, context.currentHeritageData); } },
        updateFilteredProjectList(list) { assert.equal(list.length, 1); assert.equal(list[0].id, 19); },
    };
    context.window = context;
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../../js/pages/heritage/heritage-filters.js'), 'utf8'), context);
    context.HeritageFilters.applyFilters([
        { ...item, levels: ['国家级', '省级'], category_id: 'wood', region_ids: ['village', 'baoji'] },
        { ...item, id: 20, levels: ['国家级'], category_id: 'wood', region_ids: ['baoji'] },
        { ...item, id: 21, levels: ['省级'], category_id: 'wood', region_ids: ['xian'] },
    ]);
});

function pendingBasemap() {
    const { context, moves } = mapHarness();
    vm.runInContext('map = null', context);
    const status = element(), message = element(), retry = element(), expand = element();
    const stage = element(), preview = element();
    const fields = {
        'basemap-status': status, 'basemap-message': message, 'basemap-retry': retry,
        'map-expand-points': expand, 'baidu-map': stage, 'heritage-preview': preview
    };
    context.document.getElementById = id => fields[id];
    context.getMapConfig = async () => ({ enabled: true, bmap_ak: 'test' });
    return { context, moves, status, message, retry, expand, stage, preview };
}

test('map does not inject SDK scripts for offline, blank or stale configuration', async () => {
    const { context, message, retry, status, expand } = pendingBasemap();
    let requests = 0;
    context.loadMapScript = async () => { requests++; throw new Error('unexpected script'); };
    for (const config of [{ enabled: false }, { enabled: true, bmap_ak: '  ' },
                          { status: 'success', bmap_ak: 'local-offline' }]) {
        context.getMapConfig = async () => config;
        await context.loadBasemap();
    }
    assert.equal(requests, 0);
    assert.equal(status.hidden, false);
    assert.equal(message.textContent, '地图暂不可用');
    assert.equal(status.classList.contains('is-loading'), false);
    assert.equal(retry.hidden, true);
    assert.equal(expand.disabled, true);
});

test('region filter scopes cross-city points and keeps a listed project with no local marker', () => {
    const { context, moves } = mapHarness();
    const region = { value: '' };
    const card = { hidden: false, dataset: { projectId: String(item.id) } };
    const fields = { 'map-region-filter': region, 'heritage-preview': card };
    context.document.getElementById = id => fields[id] || { value: '' };
    context.updateFilteredProjectList = () => {};
    const selected = [];
    context.showHeritagePreview = (project, index) => selected.push(project.points[index]?.lng);
    const projects = context.joinMapProjects({
        projects: [{ ...item, region_ids: ['a', 'b', 'c'] }],
        points: [
            { ...point(item), region_ids: ['a'] },
            { ...point({ ...item, lng: 109 }, false), region_ids: ['b', 'county'] }
        ]
    });
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../../js/pages/heritage/heritage-filters.js'), 'utf8'), context);
    const filter = value => {
        region.value = value;
        context.HeritageFilters.applyFilters(projects);
        return Array.from(context.MapCore.getMarkers(), marker => marker.getPosition().lng);
    };
    context.currentHeritageData = projects;
    context.MapCore.addMarkers(projects);
    context.MapCore.preview(projects[0]);
    assert.deepEqual(filter('b'), [109]);
    assert.deepEqual(filter(''), [item.lng, 109]);
    assert.deepEqual(filter('c'), []);
    assert.equal(context.currentHeritageData.length, 1);
    assert.equal(card.hidden, false);
    assert.deepEqual(filter('a'), [item.lng]);
    assert.deepEqual(selected, [item.lng, 109, 109, undefined, item.lng]);
    assert.deepEqual(moves.map(move => move.lng), [item.lng, 109, item.lng]);
    assert.equal(projects[0].points.length, 2);
});

test('changing region reveals offscreen results without disturbing a visible region or category change', () => {
    const { context, moves } = mapHarness(true);
    const fields = { 'heritage-preview': { hidden: true, dataset: {} }, 'map-expand-points': { checked: true } };
    for (const name of ['level', 'category', 'region']) {
        fields[`map-${name}-filter`] = { value: '', replaceChildren() {}, add() {} };
    }
    context.document.getElementById = id => fields[id];
    context.Option = class {};
    context.updateFilteredProjectList = () => {};
    let visible = false;
    context.testMap.getBounds = () => ({ containsPoint: point => visible && point.lng === 109 });
    context.testMap.getZoom = () => 11;
    context.testMap.getViewport = points => {
        assert.deepEqual(Array.from(points, p => p.lng), [109, 110]);
        return { center: { lng: 109.5, lat: item.lat }, zoom: 9 };
    };
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../../js/pages/heritage/heritage-filters.js'), 'utf8'), context);
    const data = context.joinMapProjects({
        projects: [{ ...item, levels: [item.level], region_ids: ['a', 'b', 'c'], category_id: 'art' }],
        points: [item.lng, 109, 110].map((lng, i) => ({
            ...point({ ...item, lng }, !i), region_ids: [i ? 'b' : 'a']
        }))
    });
    context.HeritageFilters.initFilters(data, ['a', 'b', 'c'].map(id => ({ id, name: id })));
    const region = fields['map-region-filter'];
    const change = value => { region.value = value; region.onchange(); };
    const category = fields['map-category-filter'];
    category.value = 'art';
    category.onchange();
    change('c');
    assert.equal(moves.length, 0);
    change('b');
    assert.deepEqual(moves, [{ lng: 109.5, lat: item.lat, zoom: 9 }]);
    change('a');
    assert.deepEqual(moves[1], { lng: item.lng, lat: item.lat, zoom: 11 });
    visible = true;
    change('b');
    vm.runInContext('map = null', context);
    change('a');
    assert.equal(moves.length, 2);
});

test('a failed SDK load keeps the preview usable and retry waits for tiles before locating it', async () => {
    const { context, moves, status, message, retry, expand, stage, preview } = pendingBasemap();
    const projects = context.joinMapProjects({
        projects: [item], points: [point(item), point({ ...item, lng: 109 }, false)]
    });
    context.currentHeritageData = projects;
    let previews = 0;
    context.showHeritagePreview = () => { previews++; preview.hidden = false; };
    context.loadMapScript = async () => { throw new Error('offline'); };
    const loading = context.loadBasemap();
    context.MapCore.addMarkers(projects);
    context.MapCore.preview(projects[0], 1);
    assert.equal(message.textContent, '地图加载中…');
    assert.equal(status.classList.contains('is-loading'), true);
    assert.equal(stage.innerHTML, '');
    await loading;
    assert.equal(message.textContent, '地图加载失败');
    assert.equal(status.classList.contains('is-loading'), false);
    assert.equal(retry.hidden, false);
    assert.equal(stage.innerHTML, '');
    assert.equal(previews, 1);

    const tiles = Promise.withResolvers();
    context.BMap.Map = class { constructor() { return context.testMap; } };
    context.testMap.addEventListener = (name, handler) => {
        if (name === 'tilesloaded') tiles.resolve(handler);
    };
    context.testMap.removeEventListener = () => {};
    context.loadMapScript = async () => {};
    context.MapCore.addMapControls = context.MapCore.addShaanxiBoundary = () => {};
    context.setTimeout = setTimeout;
    context.clearTimeout = clearTimeout;
    const retrying = context.loadBasemap();
    const ready = await tiles.promise;
    assert.equal(status.classList.contains('is-loading'), true);
    assert.equal(retry.hidden, true);
    assert.equal(context.MapCore.getMarkers().length, 0);
    ready();
    await retrying;
    assert.equal(status.hidden, true);
    assert.equal(expand.disabled, false);
    assert.equal(moves.at(-1).lng, 109);
    assert.equal(context.MapCore.getMarkers()[1].isHighlighted, true);
    assert.equal(previews, 1);
});

test('tile timeout clears the incomplete map and exposes retry even without project data', async () => {
    const { context, stage, retry, message } = pendingBasemap();
    let replacement, removed;
    stage.id = 'baidu-map';
    stage.replaceWith = node => { replacement = node; };
    context.loadMapScript = async () => {};
    context.BMap.Map = class {
        addEventListener() {}
        removeEventListener(name) { removed = name; }
        centerAndZoom() {}
    };
    context.setTimeout = callback => callback();
    context.clearTimeout = () => {};
    await context.loadBasemap();
    assert.equal(removed, 'tilesloaded');
    assert.equal(replacement.id, 'baidu-map');
    assert.equal(message.textContent, '地图加载失败');
    assert.equal(retry.hidden, false);
    assert.equal(context.map, null);
});

test('changing only the location preserves project DOM and does not display GIS notes', () => {
    const {context, content} = surface();
    const placeLabel = element();
    const select = element();
    const neighbors = {replaceChildren() {}};
    content.querySelector = name => ({
        '.place-label span': placeLabel,
        '.preview-place select': select, '.shared-projects': neighbors,
    })[name];
    const project = {...item, points: [
        {name: '南郑区', precision: '行政区概览（relation label 点）', kind: '文化关联区域'},
        {name: '汉中市', precision: '市级', kind: '文化关联区域'},
    ]};
    context.showHeritagePreview(project);
    assert.match(content.innerHTML, /data-unified-select/);
    assert.doesNotMatch(content.innerHTML, /relation label|文化关联区域|参考点|范围示意|不用于导航|preview-location-notice/);
    assert.match(content.innerHTML, /南郑区/);
    assert.equal(placeLabel.textContent, '相关地区');
    Object.defineProperty(content, 'innerHTML', {set() { assert.fail('project was remounted'); }});
    context.showHeritagePreview(project, 1);
    assert.equal(placeLabel.textContent, '相关地区');
    assert.equal(select.value, '1');
});

test('filtering keeps the current sublocation without recentering until the project leaves the results', () => {
    const {context, moves} = mapHarness(true);
    const core = context.MapCore;
    const project = {...item, levels: ['国家级'], category_id:'art', region_ids:['baoji']};
    const data = context.joinMapProjects({
        projects:[project], points:[point(project), point({...item,lng:109}, false)]
    });
    const card = {hidden:false, dataset:{projectId:String(item.id)}};
    const fields = {'heritage-preview':card,'map-category-filter':{value:'art'},'map-expand-points':{checked:true}};
    context.document.getElementById = id => fields[id] || {value:''};
    context.currentHeritageData = data;
    context.updateFilteredProjectList = () => {};
    const indices = [];
    context.showHeritagePreview = (project, index) => indices.push(index);
    core.addMarkers(data);
    core.preview(data[0], 1);
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../../js/pages/heritage/heritage-filters.js'), 'utf8'), context);
    context.HeritageFilters.applyFilters(data);
    assert.deepEqual(indices, [1,1]);
    assert.equal(moves.length, 1);
    assert.equal(card.hidden, false);
    fields['map-category-filter'].value = 'other';
    context.HeritageFilters.applyFilters(data);
    assert.equal(card.hidden, true);
    assert.equal(card.dataset.projectId, undefined);
});
