/**
 * 非遗地图左侧栏功能管理
 * 包括筛选功能、项目清单、预览和收藏系统
 */

// 全局变量

const compactMapViewport = window.matchMedia('(max-width: 1140px)');
const mapLoadingMarkup = document.getElementById('filtered-project-list').innerHTML;

window.showMapListState = function(state) {
    const list = document.getElementById('filtered-project-list');
    list.setAttribute('aria-busy', String(state === 'loading'));
    const count = document.querySelector('.project-count');
    if (count) {
        count.textContent = state === 'loading' ? '加载中' : (state === 'empty' ? '0 项' : '暂不可用');
    }
    if (state === 'loading') {
        list.innerHTML = mapLoadingMarkup;
        return;
    }
    if (state === 'empty') {
        list.innerHTML = '<div class="project-empty"><p>暂无非遗项目数据</p></div>';
        return;
    }
    list.innerHTML = '<div class="project-empty"><p>项目暂时未能加载</p><button type="button" class="project-retry">重新加载</button></div>';
    list.querySelector('.project-retry')?.addEventListener('click', () => window.MapCore.reloadData());
};

function positionProjectPreview() {
    const preview = document.getElementById('heritage-preview');
    const inSidebar = compactMapViewport.matches && !document.fullscreenElement;
    const container = document.querySelector(inSidebar ? '.sidebar-content' : '.map-stage');
    container.appendChild(preview);
    setSidebarExpanded(inSidebar && !preview.hidden);
}

function setSidebarExpanded(expanded) {
    document.querySelector('.map-sidebar').classList.toggle('is-expanded', expanded);
    const toggle = document.querySelector('.sidebar-toggle');
    toggle.setAttribute('aria-expanded', String(expanded));
    toggle.textContent = expanded ? '收起面板 ↓' : '浏览项目 ↑';
}

document.querySelector('.sidebar-toggle').addEventListener('click', function() {
    setSidebarExpanded(this.getAttribute('aria-expanded') !== 'true');
});
document.querySelector('.preview-close').addEventListener('click', () => {
    const preview = document.getElementById('heritage-preview');
    preview.hidden = true;
    delete preview.dataset.projectId;
    window.MapCore.clearSelection();
    window.MapCore.addMarkers(window.currentHeritageData);
    const row = document.querySelector('.project-item.active');
    if (row) {
        row.classList.remove('active');
        row.setAttribute('aria-pressed', 'false');
        row.focus({ preventScroll: true });
    }
});
positionProjectPreview();
compactMapViewport.addEventListener('change', positionProjectPreview);
document.addEventListener?.('fullscreenchange', positionProjectPreview);

function escapeMapText(value) {
    return String(value ?? '').replace(/[&<>"']/g, character => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    })[character]);
}

/**
 * 初始化左侧栏
 * @param {Array} heritageData 非遗项目数据
 */
function initSidebar(heritageData, regions) {
    window.heritageData = heritageData;
    document.getElementById('heritage-preview').hidden = true;
    window.HeritageFilters.initFilters(heritageData, regions);
}

/**
 * 更新项目清单
 * @param {Array} items 筛选后的项目数组
 */
window.updateFilteredProjectList = function(items) {
    const listContainer = document.getElementById('filtered-project-list');
    
    // 如果容器不存在，记录错误并返回
    if (!listContainer) {
        console.error('无法找到项目清单容器 #filtered-project-list');
        return;
    }
    
    // 清空列表
    listContainer.innerHTML = '';
    listContainer.setAttribute('aria-busy', 'false');
    const countElement = document.querySelector('.project-count');
    if (countElement) countElement.textContent = `${Array.isArray(items) ? items.length : 0} 项`;
    const preview = document.getElementById('heritage-preview');
    if (!Array.isArray(items) || !items.some(item => String(item.id) === preview.dataset.projectId)) {
        preview.hidden = true;
    }
    
    // 如果items不是数组或为空，显示提示
    if (!Array.isArray(items) || items.length === 0) {
        listContainer.innerHTML = '<div class="project-empty">没有符合条件的项目</div>';
        return;
    }
    
    // 对项目按级别和名称排序
    try {
        const sortedItems = [...items].sort((a, b) => {
            // 首先按级别排序
            const levelOrder = {
                '国家级': 1,
                '省级': 2,
                '市级': 3,
                '县级': 4,
                '其他': 5
            };
            
            const levelA = levelOrder[a?.level] || 5;
            const levelB = levelOrder[b?.level] || 5;
            
            if (levelA !== levelB) {
                return levelA - levelB;
            }
            
            // 如果级别相同，按名称排序
            return (a?.name || '').localeCompare((b?.name || ''), 'zh-CN');
        });
        
        // 添加项目到列表
        sortedItems.forEach(item => {
            if (!item) return;
            
            const projectItem = document.createElement('button');
            projectItem.type = 'button';
            projectItem.className = 'project-item';
            const selected = String(item.id) === preview.dataset.projectId;
            projectItem.classList.toggle('active', selected);
            projectItem.setAttribute('aria-pressed', String(selected));
            projectItem.dataset.id = item.id || 0;
            
            // 设置项目内容
            projectItem.innerHTML = `
                <span class="project-row-title">
                    <span class="project-name">${escapeMapText(item.name || '未命名项目')}</span>
                    ${item.level ? `<span class="project-level">${escapeMapText(item.level)}</span>` : ''}
                </span>
                <span class="project-row-bottom">
                    <span class="project-row-meta">${[item.category, item.region].filter(Boolean).map(escapeMapText).join(' · ')}</span>
                    <span class="project-positions">${item.points?.length ? item.points.length + " 处地点" : "暂无地点"}</span>
                </span>
            `;
            
            // 添加点击事件，定位到地图标记
            projectItem.addEventListener('click', function() {
                window.MapCore.preview(item);
            });
            
            // 添加到列表
            listContainer.appendChild(projectItem);
        });
        
        // 添加项目数量统计
        
    } catch (error) {
        console.error('更新项目清单失败:', error);
        listContainer.innerHTML = '<div class="project-empty">加载项目列表失败</div>';
    }
}

function showLoginPrompt() {
    if (typeof LoginModal !== 'undefined') {
        LoginModal.showForFavorite({
            autoRedirect: true
        });
    } else {
        // 降级方案：创建提示框
        const promptDiv = document.createElement('div');
        promptDiv.className = 'login-prompt';
        promptDiv.innerHTML = `
            <div class="login-prompt-content">
                <h3>需要登录</h3>
                <p>收藏功能需要登录后才能使用</p>
                <div class="login-prompt-actions">
                    <button id="go-login" class="login-btn">去登录</button>
                    <button id="cancel-login" class="cancel-btn">取消</button>
                </div>
            </div>
        `;
        
        // 添加到页面
        document.body.appendChild(promptDiv);
        
        // 添加事件监听
        document.getElementById('go-login').addEventListener('click', function() {
            // 跳转到登录页面
            const isInPagesDir = window.location.pathname.includes('/pages/');
            const loginPath = isInPagesDir ? 'login.html' : 'pages/login.html';
            window.location.href = loginPath;
        });
        
        document.getElementById('cancel-login').addEventListener('click', function() {
            // 移除提示框
            promptDiv.remove();
        });
    }
}

function setCollected(button, collected) {
    button.classList.toggle('collected', collected);
    button.setAttribute('aria-pressed', String(collected));
    button.title = collected ? '取消收藏' : '收藏此项目';
    button.textContent = collected ? '已收藏' : '收藏';
}

async function bindFavorite(button, id) {
    button.disabled = true;
    const loggedIn = await window.checkLoginStatus?.();
    let collected = false;
    if (loggedIn) {
        try {
            collected = await window.heritageAPI.checkFavoriteStatus(id);
        } catch {
            button.title = '收藏状态暂不可用';
            return;
        }
    }
    setCollected(button, collected);
    button.disabled = false;
    button.onclick = async () => {
        if (!loggedIn) return showLoginPrompt();
        button.disabled = true;
        try {
            if (collected) await window.heritageAPI.removeFavorite(id);
            else await window.heritageAPI.addFavorite(id);
            collected = !collected;
            setCollected(button, collected);
            window.showToast(collected ? '已添加到收藏' : '已取消收藏');
        } catch {
            window.showToast('收藏操作失败，请稍后再试');
        } finally {
            button.disabled = false;
        }
    };
}

// 地区可能只与申报或传承有关，不能一律称为流布地或参观地点。
function pointKind(point) {
    if (point.kind === '文化关联区域') return '相关地区';
    if (point.kind === '民俗与仪式场所') return '仪式场所';
    if (point.kind === '实物与建筑实例') return '相关地点';
    return point.kind || '相关地点';
}

function previewPositions(item, pointIndex) {
    const current = item.points?.[pointIndex];
    if (!current) return '';
    const choices = item.points.map((point, index) =>
        `<option value="${index}" ${index === pointIndex ? 'selected' : ''}>${escapeMapText(point.name)}</option>`
    ).join('');
    return `<div class="preview-positions">
        <div class="preview-place">
            <span class="place-label"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M20 10c0 5-8 12-8 12S4 15 4 10a8 8 0 1 1 16 0Z"/><circle cx="12" cy="10" r="2.7"/></svg><span>${escapeMapText(pointKind(current))}</span></span>
            ${item.points.length > 1 ? `<select data-unified-select aria-label="切换地点">${choices}</select>`
                : `<strong>${escapeMapText(current.name)}</strong>`}
        </div>
        <div class="shared-projects"></div>
    </div>`;
}

function updatePosition(content, item, pointIndex, shared) {
    const point = item.points?.[pointIndex];
    if (!point) return;
    content.querySelector('.place-label span').textContent = pointKind(point);
    const select = content.querySelector('.preview-place select');
    if (select) {
        select.value = String(pointIndex);
        select.onchange = () => window.MapCore.preview(item, Number(select.value));
    }
    const neighbors = content.querySelector('.shared-projects');
    neighbors.replaceChildren();
    if (shared.length) {
        const list = document.createElement('div');
        list.className = 'neighbor-list';
        const direct = shared.length === 1 && shared[0].name.length <= 10;
        const heading = document.createElement(direct ? 'div' : 'summary');
        heading.className = 'neighbor-heading';
        heading.innerHTML = '<span class="place-label"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>同地非遗</span>';
        if (direct) {
            neighbors.append(heading);
        } else {
            const group = document.createElement('details');
            const count = document.createElement('span');
            const label = '查看 ' + shared.length + ' 项';
            count.textContent = label;
            group.ontoggle = () => { count.textContent = group.open ? '收起' : label; };
            heading.append(count);
            group.append(heading, list);
            neighbors.append(group);
        }
        for (const project of shared) {
            const link = document.createElement('button');
            link.type = 'button';
            link.textContent = project.name;
            link.onclick = () => {
                const index = project.points.findIndex(other => other.key === point.key);
                if (index >= 0) window.MapCore.preview(project, index);
            };
            (direct ? heading : list).append(link);
        }
    }
    window.UnifiedSelect?.enhance(content);
    window.UnifiedSelect?.refresh(content);
}

let previewPoints = [];

/**
 * 显示项目预览
 * @param {Object} item 项目数据
 */
window.showHeritagePreview = function(item, pointIndex = 0, shared = []) {
    if (!item) return;
    
    const previewContainer = document.getElementById('heritage-preview');
    if (!previewContainer) return;
    
    const previewContent = previewContainer.querySelector('.preview-content');
    if (!previewContent) return;
    if (compactMapViewport.matches && !document.fullscreenElement) setSidebarExpanded(true);
    const points = item.points || [];
    const changed = points.length !== previewPoints.length || points.some((p, i) => p !== previewPoints[i]);
    previewPoints = points;
    // 筛选同一项目时只重建有变化的地点选项，保留图片、收藏状态和滚动位置。
    if (!previewContainer.hidden && previewContainer.dataset.projectId === String(item.id)) {
        if (changed) {
            previewContent.querySelector('.preview-positions')?.remove();
            previewContent.querySelector('.preview-actions').insertAdjacentHTML('beforebegin', previewPositions(item, pointIndex));
        }
        updatePosition(previewContent, item, pointIndex, shared);
        return;
    }
    document.querySelectorAll('.project-item').forEach(row => {
        const selected = row.dataset.id === String(item.id);
        row.classList.toggle('active', selected);
        row.setAttribute('aria-pressed', String(selected));
        if (selected) row.scrollIntoView({ block: 'nearest' });
    });
    const description = item.description || '';
    const imageUrl = window.heritageImages.getMainImageUrl(item);
    
    const previewHTML = `
        <div class="preview-card">
            <div class="preview-image-frame">
                <img class="preview-image" src="${escapeMapText(imageUrl)}" alt="${escapeMapText(item.name || '非遗项目')}图片" decoding="async">
                <span class="preview-image-state">图片加载中…</span>
            </div>
            <div class="preview-info">
                <div class="preview-heading">
                    <h3 class="preview-title">${escapeMapText(item.name || '未命名项目')}</h3>
                    ${item.level ? `<span class="project-level">${escapeMapText(item.level)}</span>` : ''}
                </div>
                <p class="preview-meta">${[item.category, item.region].filter(Boolean).map(escapeMapText).join(' · ')}</p>
                <p class="preview-desc">${escapeMapText(description || '暂无介绍')}</p>
                ${previewPositions(item, pointIndex)}
                <div class="preview-actions">
                    <a href="heritage-detail.html?id=${encodeURIComponent(item.id)}" class="detail-btn" target="_blank" rel="noopener">查看详情</a>
                    <button class="collect-btn" data-id="${escapeMapText(item.id)}" title="收藏此项目">收藏</button>
                </div>
            </div>
        </div>
    `;
    
    // 更新预览内容
    previewContent.innerHTML = previewHTML;
    previewContainer.dataset.projectId = String(item.id);
    previewContainer.hidden = false;
    previewContainer.scrollTop = 0;
    updatePosition(previewContent, item, pointIndex, shared);
    const image = previewContent.querySelector('.preview-image');
    const imageState = previewContent.querySelector('.preview-image-state');
    const settleImage = () => {
        const loaded = image.naturalWidth > 0;
        image.hidden = !loaded;
        image.classList.toggle('is-loaded', loaded);
        imageState.hidden = loaded;
        imageState.textContent = loaded ? '' : '暂无可用图片';
    };
    if (image) {
        image.addEventListener('load', settleImage);
        image.addEventListener('error', settleImage);
        if (image.complete) settleImage();
    }
    
    const collectBtn = previewContent.querySelector('.collect-btn');
    if (collectBtn) bindFavorite(collectBtn, item.id);
};

window.initSidebar = initSidebar;
