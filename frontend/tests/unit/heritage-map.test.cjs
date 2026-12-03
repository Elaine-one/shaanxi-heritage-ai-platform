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
        MapCore: { selectProject(item) { moves.push(item.id); return true; } },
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

test('map zero results resets count, hides stale details, and escapes heritage text', () => {
    const page = surface();
    page.context.updateFilteredProjectList([{ ...item, name: '<img src=x onerror=alert(1)>' }]);
    assert.ok(page.list.children[0].innerHTML.includes('&lt;img'));
    assert.ok(page.list.children[0].innerHTML.includes('国家级名录'));
    assert.ok(page.list.children[0].innerHTML.includes('★★★★★'));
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

test('map core locates successive project identities and recreates hover labels after every switch', () => {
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
    const second = { ...item, id: 17, name: '合阳提线木偶戏', lng: 110.148, lat: 35.237 };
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
