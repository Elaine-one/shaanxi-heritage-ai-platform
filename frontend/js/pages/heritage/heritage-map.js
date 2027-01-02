// 非遗地图核心功能

// 声明全局变量
let map = null; // 百度地图实例
let markers = []; // 地图标记数组
let markerClusterer = null; // 点聚合管理实例
let currentHighlightedMarker = null; // 当前高亮的标记

let markerLabel = null;
let mapTypeControl = null;
let mapScaleControl = null;

function positionMapControls() {
    if (!map || !mapTypeControl) return;
    const sidebar = document.querySelector('.map-sidebar');
    const stage = document.querySelector('.map-stage');
    const compact = window.matchMedia('(max-width: 760px)').matches;
    const left = compact || document.fullscreenElement ? 16 :
        Math.round(sidebar.getBoundingClientRect().right - stage.getBoundingClientRect().left + 12);
    mapTypeControl.setOffset(new window.BMap.Size(left, 16));
    if (mapScaleControl) mapScaleControl.setOffset(new window.BMap.Size(left, 12));
}
window.addEventListener('resize', positionMapControls);
document.addEventListener('fullscreenchange', positionMapControls);

function mapMarkerIcon(selected = false, approximate = false) {
    const size = selected ? 32 : approximate ? 22 : 27;
    return new window.BMap.Icon(
        selected ? '/static/images/marker-highlight.png' : '/static/images/marker.png',
        new window.BMap.Size(size, size), {
            imageSize: new window.BMap.Size(size, size),
            anchor: new window.BMap.Size(size / 2, size)
        });
}

function clearMarkerLabel() {
    if (markerLabel) map.removeOverlay(markerLabel);
    markerLabel = null;
}

function showMarkerLabel(marker) {
    clearMarkerLabel();
    const content = document.createElement('span');
    const count = marker.entries.length;
    content.textContent = marker.customData.name + (count > 1 ? ` 等${count}项` : '');
    markerLabel = new window.BMap.Label(content.outerHTML, {
        position: marker.getPosition(),
        offset: new window.BMap.Size(15, -34)
    });
    markerLabel.setStyle({
        color: '#4f4333',
        fontSize: '13px',
        lineHeight: '1.5',
        backgroundColor: '#fffdf8',
        border: '1px solid #d5c6ad',
        borderRadius: '5px',
        padding: '5px 9px',
        boxShadow: '0 2px 8px rgba(50, 38, 20, .12)',
        whiteSpace: 'nowrap',
        zIndex: 10000
    });
    map.addOverlay(markerLabel);
}

/**
 * 高亮显示标记
 * @param {BMap.Marker|null} marker 要高亮的标记，无点位的项目清除上一个标记
 */
function highlightMarker(marker, zoom) {
    // 如果有之前高亮的标记，先取消高亮
    if (currentHighlightedMarker && currentHighlightedMarker !== marker) {
        // 重置高亮状态
        currentHighlightedMarker.isHighlighted = false;
        
        // 恢复原始图标大小和颜色
        try {
            // 恢复默认图标
            const defaultIcon = mapMarkerIcon(false, true);
            currentHighlightedMarker.setIcon(defaultIcon);
            currentHighlightedMarker.customData = currentHighlightedMarker.entries[0].item;
        } catch (e) {
            console.warn('恢复标记图标时出错:', e);
        }
        
        if (markerClusterer && markers.includes(currentHighlightedMarker)) {
            markerClusterer.addMarker(currentHighlightedMarker);
        }
    }
    
    // 设置当前标记为高亮
    currentHighlightedMarker = marker;
    if (!marker) {
        clearMarkerLabel();
        return;
    }
    marker.isHighlighted = true;
    if (markerClusterer) markerClusterer.removeMarker(marker);
    map.addOverlay(marker);
    
    try {
        // 设置高亮图标
        const highlightIcon = mapMarkerIcon(true);
        marker.setIcon(highlightIcon);
    } catch (e) {
        console.warn('设置高亮图标时出错:', e);
    }
    
    showMarkerLabel(marker);
    if (zoom !== undefined) map.centerAndZoom(marker.getPosition(), zoom);

}

// 仅用于国内文化地图的近似显示。原坐标与项目/地点标识保留在业务对象上，
// 不把转换结果回存、用于定位入口或发给规划服务。
function displayPoint({ lng, lat, crs }) {
    if (!Number.isFinite(lng) || !Number.isFinite(lat) ||
        lng < 73 || lng > 136 || lat < 18 || lat > 54) return null;
    if (crs === 'BD09') return { lng, lat };
    if (crs !== 'WGS84' && crs !== 'GCJ02') return null;
    const { sin, cos, sqrt, abs, PI } = Math;
    if (crs === 'WGS84') {
        const x = lng - 105, y = lat - 35;
        const wave = value => sin(value * PI);
        const ripple = 20 * (wave(6 * x) + wave(2 * x));
        const dLat = -100 + 2*x + 3*y + .2*y*y + .1*x*y + .2*sqrt(abs(x))
            + (ripple + 20*wave(y) + 40*wave(y/3) + 160*wave(y/12) + 320*wave(y/30)) * 2/3;
        const dLng = 300 + x + 2*y + .1*x*x + .1*x*y + .1*sqrt(abs(x))
            + (ripple + 20*wave(x) + 40*wave(x/3) + 150*wave(x/12) + 300*wave(x/30)) * 2/3;
        const eccentricity2 = .006693421622965943;
        const radians = lat * PI/180;
        const scale = 1 - eccentricity2 * sin(radians)**2;
        const radius = 6378245 / sqrt(scale);
        lat += dLat * 180 * scale / (PI * radius * (1 - eccentricity2));
        lng += dLng * 180 / (PI * radius * cos(radians));
    }
    const k = PI * 3000 / 180;
    const distance = Math.hypot(lng, lat) + .00002 * sin(lat * k);
    const angle = Math.atan2(lat, lng) + .000003 * cos(lng * k);
    return { lng: distance * cos(angle) + .0065, lat: distance * sin(angle) + .006 };
}

function joinMapProjects({ projects, points }) {
    if (!Array.isArray(projects) || !Array.isArray(points)) throw new Error('地图数据格式有误');
    const byId = new Map(projects.map(item => [item.id, { ...item, points: [] }]));
    for (const point of points) {
        const item = byId.get(point.project_id);
        const bd = displayPoint(point);
        if (!item || !bd) continue;
        const key = `${point.crs}:${point.lng},${point.lat}`;
        if (!item.points.some(existing => existing.key === key)) {
            item.points.push({ ...point, key, bd });
        }
    }
    for (const item of byId.values()) {
        item.points.sort((a, b) => Number(b.overview) - Number(a.overview));
    }
    return [...byId.values()];
}

function zoomFor(point) {
    if (/市域|地级市|市级/.test(point.precision)) return 9;
    if (/区县|县级|行政区/.test(point.precision)) return 11;
    if (/乡镇|街道/.test(point.precision)) return 12;
    return 14;
}

function setBasemapState(state) {
    const status = document.getElementById('basemap-status');
    status.hidden = state === 'ready';
    status.classList.toggle('is-loading', state === 'loading');
    document.getElementById('basemap-message').textContent = {
        loading: '地图加载中…',
        disabled: '地图暂不可用',
        error: '地图加载失败',
        ready: ''
    }[state];
    document.getElementById('basemap-retry').hidden = state !== 'error';
    document.getElementById('map-expand-points').disabled = state !== 'ready';
}

// SDK 就绪时首屏图块可能仍在请求中。首屏完成后再接入当前筛选结果和选中项目。
async function loadFirstTiles(instance) {
    let timer, onReady;
    try {
        await new Promise((resolve, reject) => {
            onReady = () => resolve();
            timer = setTimeout(() => reject(new Error('地图加载超时')), 15000);
            instance.addEventListener('tilesloaded', onReady);
            instance.centerAndZoom(new window.BMap.Point(108.948024, 34.263161), 8);
        });
    } finally {
        clearTimeout(timer);
        instance.removeEventListener('tilesloaded', onReady);
    }
}

let selected = null;
let requestVersion = 0;
window.MapCore = {
    getMarkers() { return markers; },
    revealRegion() {
        // 保留手动缩放和项目定位，仅在新地区所有点都在视野外时调整。
        if (!map || !markers.length || currentHighlightedMarker) return;
        const bounds = map.getBounds();
        const points = markers.map(marker => marker.getPosition());
        if (points.some(point => bounds.containsPoint(point))) return;
        const view = points.length === 1
            ? { center: points[0], zoom: zoomFor(markers[0].entries[0].position) }
            : map.getViewport(points);
        map.centerAndZoom(view.center, Math.min(map.getZoom(), view.zoom));
    },
    selectProject(item, pointIndex = 0, recenter = true) {
        const key = item.points?.[pointIndex]?.key;
        if (!map) return false;
        const marker = markers.find(m => m.pointKey === key &&
            m.entries.some(entry => String(entry.item.id) === String(item.id)));
        if (!marker) {
            highlightMarker(null);
            return false;
        }
        marker.customData = item;
        highlightMarker(marker, recenter ? zoomFor(item.points[pointIndex]) : undefined);
        return true;
    },
    preview(item, pointIndex = 0) {
        const previousIndex = selected?.pointIndex;
        selected = { id: item.id, pointIndex, pointKey: item.points[pointIndex]?.key };
        if ((pointIndex || previousIndex) && !document.getElementById('map-expand-points')?.checked) {
            this.addMarkers(window.currentHeritageData);
        }
        this.selectProject(item, pointIndex);
        this.showPreview(item, pointIndex);
    },
    showPreview(item, pointIndex) {
        const key = item.points?.[pointIndex]?.key;
        const shared = key ? (window.currentHeritageData || []).filter(project =>
            project.id !== item.id && project.points.some(point => point.key === key)
        ) : [];
        window.showHeritagePreview(item, pointIndex, shared);
    },
    refreshSelection(items) {
        const project = items.find(item => item.id === selected?.id);
        if (!project) {
            this.clearSelection();
            return;
        }
        // 地区变化会改变同一地点的序号，先按坐标身份恢复，再回退到当前区域首点。
        const index = project.points.findIndex(point => point.key === selected.pointKey);
        selected.pointIndex = Math.max(index, 0);
        selected.pointKey = project.points[selected.pointIndex]?.key;
        this.selectProject(project, selected.pointIndex, index < 0);
        this.showPreview(project, selected.pointIndex);
    },
    clearSelection() {
        selected = null;
    },
    async init() {
        if (map) return true;
        try {
            const instance = new window.BMap.Map('baidu-map');
            await loadFirstTiles(instance);
            map = window.map = instance;
            this.addMapControls();
            this.addShaanxiBoundary();
            if (window.BMapLib?.MarkerClusterer && window.BMapLib.TextIconOverlay) {
                markerClusterer = new window.BMapLib.MarkerClusterer(map, { maxZoom: 15, gridSize: 60 });
            }
            this.addMarkers(window.currentHeritageData || []);
            const item = window.currentHeritageData?.find(project => project.id === selected?.id);
            if (item && !document.getElementById('heritage-preview').hidden) this.selectProject(item, selected.pointIndex);
            return true;
        } catch (error) {
            map = window.map = null;
            markerClusterer = mapTypeControl = mapScaleControl = null;
            currentHighlightedMarker = markerLabel = null;
            markers.length = 0;
            // 重试使用独立容器，避免上一次请求迟到的图块写入新地图。
            const stage = document.getElementById('baidu-map');
            const fresh = document.createElement('div');
            fresh.id = stage.id;
            fresh.className = 'map-view';
            stage.replaceWith(fresh);
            throw error;
        }
    },
    async reloadData() {
        const version = ++requestVersion;
        window.showMapListState?.('loading');
        try {
            const [payload, regions] = await Promise.all([
                window.API.heritage.getMap(),
                window.API.heritage.getRegions()
            ]);
            if (version !== requestVersion) return;
            const data = joinMapProjects(payload);
            window.initSidebar(data, regions);
            if (!data.length) window.showMapListState('empty');
            const target = Number(new URLSearchParams(window.location.search).get('id'));
            const item = window.currentHeritageData?.find(project => project.id === target);
            if (item) this.preview(item);
        } catch (error) {
            if (version !== requestVersion) return;
            console.error('地图项目加载失败', error);
            window.showMapListState?.('error');
        }
    },
    addMarkers(data) {
        if (!map) return;
        this.clearMarkers();
        const grouped = new Map();
        for (const item of data) {
            item.points.forEach((position, index) => {
                // 默认概览只放主点，展开后显示所有不同坐标。
                if (index && !document.getElementById('map-expand-points')?.checked &&
                    !(selected?.id === item.id && selected.pointKey === position.key)) return;
                if (!grouped.has(position.key)) grouped.set(position.key, []);
                grouped.get(position.key).push({ item, index, position });
            });
        }
        for (const [key, entries] of grouped) {
            const { item, position, index } = entries[0];
            const point = new window.BMap.Point(position.bd.lng, position.bd.lat);
            const marker = new window.BMap.Marker(point, { icon: mapMarkerIcon(false, true) });
            marker.entries = entries;
            marker.pointKey = key;
            marker.customData = item;
            marker.setTitle(entries.map(entry => entry.item.name).join('、'));
            marker.addEventListener('click', () => this.preview(item, index));
            marker.addEventListener('mouseover', () => showMarkerLabel(marker));
            marker.addEventListener('mouseout', () => {
                if (currentHighlightedMarker) showMarkerLabel(currentHighlightedMarker);
                else clearMarkerLabel();
            });
            markers.push(marker);
            if (!markerClusterer) map.addOverlay(marker);
        }
        markerClusterer?.addMarkers(markers);
    },
    clearMarkers() {
        clearMarkerLabel();
        currentHighlightedMarker = null;
        markerClusterer?.clearMarkers();
        markers.forEach(marker => map.removeOverlay(marker));
        markers.length = 0;
    },
    refreshMap() {
        this.reloadData();
    },
    addMapControls: function() {
        // 添加缩放控件
        const navControl = new window.BMap.NavigationControl({
            anchor: window.BMAP_ANCHOR_TOP_RIGHT,
            type: window.BMAP_NAVIGATION_CONTROL_LARGE
        });
        map.addControl(navControl);
        
        // 添加比例尺控件
        mapScaleControl = new window.BMap.ScaleControl();
        map.addControl(mapScaleControl);
        
        // 添加地图类型控件
        mapTypeControl = new window.BMap.MapTypeControl({
            mapTypes: [window.BMAP_NORMAL_MAP, window.BMAP_HYBRID_MAP],
            anchor: window.BMAP_ANCHOR_TOP_LEFT
        });
        map.addControl(mapTypeControl);
        positionMapControls();
        
        // 启用滚轮缩放
        map.enableScrollWheelZoom(true);
        
        // 添加地图工具栏（使用工具栏模块）
        if (window.MapToolbar && typeof window.MapToolbar.create === 'function') {
            window.MapToolbar.create(map);
            window.MapToolbar.addTooltips();
        }
    },
    
    /**
     * 添加陕西省边界
     */
    addShaanxiBoundary: function() {
        // 创建行政区域覆盖物
        const bdary = new window.BMap.Boundary();
        
        // 获取陕西省边界
        bdary.get('陕西省', function(rs) {
            try {
                if (!rs || !rs.boundaries || rs.boundaries.length === 0) {
                    return;
                }

                // 遍历所有边界
                for (let i = 0; i < rs.boundaries.length; i++) {
                    if (!rs.boundaries[i]) continue;
                    // 创建多边形覆盖物
                    const ply = new window.BMap.Polygon(rs.boundaries[i], {
                        strokeWeight: 2,
                        strokeColor: "#E83B36",
                        fillColor: "#FFD0CE",
                        fillOpacity: 0.1
                    });
                    // 添加覆盖物
                    map.addOverlay(ply);
                }
                
            } catch (error) {
                console.error('添加陕西省边界失败:', error.message);
            }
        });
    },
    

};

// 项目列表和地图独立加载。只有后端明确启用在线底图时才请求百度。
async function loadBasemap() {
    if (map) return;
    setBasemapState('loading');
    try {
        const config = await window.getMapConfig();
        const ak = typeof config.bmap_ak === 'string' ? config.bmap_ak.trim() : '';
        if (config.enabled !== true || !ak) {
            setBasemapState('disabled');
            return;
        }
        if (!window.BMap?.Map) {
            await loadMapScript(`api?v=3.0&ak=${encodeURIComponent(ak)}&callback=initializeMapAndCore`, true);
        }
        // 聚合扩展依赖 TextIconOverlay。扩展不可用时保留普通标记。
        try {
            await loadMapScript('library/TextIconOverlay/1.2/src/TextIconOverlay_min.js');
            await loadMapScript('library/MarkerClusterer/1.2/src/MarkerClusterer_min.js');
        } catch {
            console.warn('地图聚合暂不可用，使用普通标记');
        }
        await window.MapCore.init();
        setBasemapState('ready');
    } catch {
        setBasemapState('error');
    }
}

function loadMapScript(path, useCallback = false) {
    return new Promise((resolve, reject) => {
        const script = document.createElement('script');
        const timer = setTimeout(() => finish(false), 10000);
        function finish(ok) {
            clearTimeout(timer);
            if (useCallback) window.initializeMapAndCore = () => {};
            if (ok) resolve();
            else reject(new Error('底图加载失败'));
        }
        if (useCallback) window.initializeMapAndCore = () => finish(!!window.BMap?.Map);
        else script.onload = () => finish(true);
        script.onerror = () => finish(false);
        script.src = 'https://api.map.baidu.com/' + path;
        document.head.appendChild(script);
    });
}

document.addEventListener('DOMContentLoaded', () => {
    document.getElementById('basemap-retry').addEventListener('click', loadBasemap);
    window.MapCore.reloadData();
    loadBasemap();
});
