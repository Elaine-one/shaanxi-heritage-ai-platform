const escapeHtml = (value) => Sanitizer.escapeText(value);

// 页面加载完成后执行

document.addEventListener('DOMContentLoaded', function() {
    
    // 获取URL参数中的项目ID
    const urlParams = new URLSearchParams(window.location.search);
    const itemId = Number(urlParams.get('id'));
    
    // 检查ID是否有效
    if (!Number.isSafeInteger(itemId) || itemId < 1) {
        console.error('项目ID无效');
        showErrorMessage('项目ID无效，请返回列表页重新选择');
        return;
    }
    
    // 显示加载中
    showLoading();
    
    // 从API获取详情数据
    heritageAPI.getItemDetail(itemId)
        .then(item => {
            
            if (!item) {
                showErrorMessage('未找到该非遗项目');
                return;
            }
            
            // 渲染详情
            renderHeritageDetail(item);
            
            // 隐藏加载中
            hideLoading();
            
            // 添加到浏览历史
            if (typeof addToHistory === 'function') {
                addToHistory(item);
            }
        })
        .catch(error => {
            console.error('加载详情失败:', error);
            showErrorMessage('加载详情失败，请稍后重试');
        });
        
    // 添加收藏按钮点击事件监听
    document.addEventListener('click', function(e) {
        if (e.target && e.target.closest && e.target.closest('#favorite-btn')) {
            e.preventDefault();
            toggleFavorite(itemId);
        }
    });
});

// 使用 utils/notify.js 暴露的错误提示函数
function showErrorMessage(message) {
    if (window.Notify && typeof window.Notify.showErrorMessage === 'function') {
        window.Notify.showErrorMessage(message, 'heritage-detail-container');
    } else {
        // 回退到原有实现
        const detailContainer = document.querySelector('.heritage-detail-container');
        if (detailContainer) {
            detailContainer.innerHTML = `
                <div class="error-message">
                    <h2>出错了</h2>
                    <p>${message}</p>
                    <a href="non-heritage-list.html" class="back-button">返回列表页</a>
                </div>
            `;
        }
    }
}

function externalLink(url, label) {
    const href = Sanitizer.sanitizeExternalURL(url);
    return href
        ? `<a href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer">${escapeHtml(label)}</a>`
        : escapeHtml(label);
}

function metadata(values) {
    return values.filter(Boolean).map(escapeHtml).join(' · ');
}

function photoFigure(photo, cover = false) {
    const url = Sanitizer.sanitizeMediaURL(photo?.url);
    if (!url) return '';
    const caption = photo.description || photo.title || '';
    const source = Sanitizer.sanitizeExternalURL(photo.source_url);
    const attribution = photo.attribution || photo.creator;
    const licenseInCredit = photo.license && attribution?.includes(photo.license);
    const credit = [
        escapeHtml(attribution),
        photo.credit_line !== attribution && escapeHtml(photo.credit_line),
        source && externalLink(source, '图片出处'),
        licenseInCredit
            ? Sanitizer.sanitizeExternalURL(photo.license_url) && externalLink(photo.license_url, '许可说明')
            : photo.license && externalLink(photo.license_url, photo.license),
        escapeHtml(photo.modification)
    ].filter(Boolean).join(' · ');
    return `<figure class="${cover ? 'catalog-cover' : 'gallery-item'}">
        <button type="button" class="photo-zoom" aria-label="查看大图 ${escapeHtml(photo.title || caption)}">
            <img src="${url}" alt="${escapeHtml(photo.title || caption)}" decoding="async" ${cover ? '' : 'loading="lazy"'}>
        </button>
        <figcaption class="gallery-caption">${escapeHtml(caption)}</figcaption>
        ${credit ? `<small class="photo-credit">${credit}</small>` : ''}
    </figure>`;
}

function detailSection(title, items, render) {
    if (!items?.length) return '';
    return `<section class="catalog-section">
        <h2 class="gallery-title">${escapeHtml(title)}</h2>
        <div class="catalog-facts">${items.map(render).join('')}</div>
    </section>`;
}

function entryTypeLabel(type) {
    if (!type || type === '名录项目' || type === '省级名录项目' || type === '名录项目（合并行）') return '';
    if (type === '名录项目（合并项目子项）') return '子项';
    return type.replace(/^省级名录项目（序号前标★，(.+)）$/, '$1');
}

function regionLabel(value) {
    return value?.replace('清光绪初年谱系记载地，现行区划未核', '清光绪初年谱系所载地名')
        .replace('来源所载流传乡名，现行建制未核', '资料所载乡名')
        .replace('历史地名，现行区划未核', '历史地名')
        .replace('（现行建制未核）', '');
}

function placeSummary(place) {
    const kind = place.kind === '实物与建筑实例' ? '' : place.kind;
    switch (place.visit_status) {
        case '仅有往期展演依据':
            return '曾在此展演';
        case '开放情况未确认':
            return metadata([kind, '参观前请先咨询']);
        case '有参观记录或开放公告':
            return metadata([kind]);
        case '社区仪式，不作常规游览推荐':
            return metadata([kind, '当地社区仪式']);
        default:
            return metadata([kind, place.visit_status]);
    }
}

function placeRow(place) {
    const summary = placeSummary(place);
    return `<article>
        <h3>${escapeHtml(place.name)}</h3>
        ${summary ? `<p>${summary}</p>` : ''}
        ${place.address ? `<p>${escapeHtml(place.address)}</p>` : ''}
    </article>`;
}

function recognitionRow(entry) {
    // 公布批次与扩展名录原名中的序数可以不同，分别展示，均以接口记录为准。
    const type = entryTypeLabel(entry.entry_type);
    const heading = metadata([
        entry.level, entry.year && `${entry.year}年`, entry.batch && `第${entry.batch}批公布`, type
    ]);
    // 名录中的历史类别名照录，原表列序由项目编号表达。
    const category = entry.category?.replace(/（原表类序[Ⅰ-Ⅹ]+(?:，今称[^）]+)?）$/, '');
    const applicants = entry.applicants?.join('、');
    const units = entry.protection_units_at_source?.join('、');
    // 只有明确的完整对应关系才并列展示，不按申报地和保护单位的数组顺序配对。
    const pairs = Object.entries(entry.protection_pairs || {});
    const paired = pairs.length > 0 && entry.applicants?.length === pairs.length &&
        entry.protection_units_at_source?.every(unit => pairs.some(pair => pair[1] === unit)) &&
        pairs.every(([area, unit]) => entry.applicants.includes(area) && entry.protection_units_at_source.includes(unit));
    return `<article><h3>${heading}</h3>
        <p>${metadata([entry.name, category, entry.number])}</p>
        ${entry.list_name && entry.list_name !== type ? `<p><b>名录原名</b> ${escapeHtml(entry.list_name)}</p>` : ''}
        ${entry.submission_type ? `<p>${escapeHtml(entry.submission_type)}</p>` : ''}
        ${entry.document_number ? `<p>${metadata([entry.document_number, entry.notice_signed_on])}</p>` : ''}
        ${paired ? `<p><b>申报地区与保护单位</b></p>${pairs.map(([area, unit]) =>
            `<p>${escapeHtml(area)} · ${escapeHtml(unit)}</p>`).join('')}` : ''}
        ${!paired && applicants ? `<p><b>申报地区或单位</b> ${escapeHtml(applicants)}</p>` : ''}
        ${!paired && units ? `<p><b>名录所载保护单位</b> ${escapeHtml(units)}</p>` : ''}
    </article>`;
}

function personRow(person) {
    const titles = (person.designations || []).map(d => metadata([
        d.level, d.batch && `第${d.batch}批`, d.number
    ])).filter(Boolean);
    return `<article>
        <h3>${escapeHtml(person.name)}</h3>
        <p>${escapeHtml(person.relation_type)}</p>
        ${titles.length ? `<p><b>个人认定</b> ${titles.join('、')}</p>` : ''}
        ${person.description ? `<p>${escapeHtml(person.description)}</p>` : ''}
    </article>`;
}

function sectionSources(ids, directory) {
    const rows = (ids || []).map(id => directory.get(id)).filter(Boolean);
    if (!rows.length) return '';
    return `<details class="section-sources"><summary>本节资料</summary>
        <ul>${rows.map(source => `<li>${externalLink(source.url, source.title)}</li>`).join('')}</ul>
    </details>`;
}

function catalogBody(item) {
    const sources = new Map((item.sources || []).map(source => [source.id, source]));
    const groups = new Map((item.organizations || []).map(org => [org.id, org.name]));
    const aliases = [...new Set([item.canonical_name, ...(item.aliases || [])])]
        .filter(name => name && name !== item.name);
    const gallery = (item.gallery || []).filter(photo => photo.url && photo.url !== item.cover?.url);
    const recognitions = [...(item.recognitions || [])].sort((a, b) =>
        (a.year ?? Infinity) - (b.year ?? Infinity));
    const badges = [item.level, item.category, item.region, item.international && '涉及联合国教科文组织名录']
        .filter(Boolean).map(value => `<span class="heritage-meta-item">${escapeHtml(value)}</span>`).join('');
    return `
        <h1 class="heritage-title">${escapeHtml(item.name)}</h1>
        <div class="heritage-actions">
            <a href="heritage-map.html?id=${encodeURIComponent(item.id)}">在文化地图查看</a>
            <button id="favorite-btn" disabled type="button" class="heritage-favorite-btn" aria-pressed="false">收藏</button>
        </div>
        <div class="heritage-info-section">
            ${photoFigure(item.cover, true)}
            <div class="heritage-basic-info">
                <div class="heritage-meta">${badges}</div>
                ${aliases.length ? `<p class="catalog-alias">相关名称　${escapeHtml(aliases.join('、'))}</p>` : ''}
                <p class="heritage-description">${escapeHtml(item.description)}</p>
            </div>
        </div>
        <div class="catalog-story">
            ${(item.sections || []).map(section => `<section>
                <h2 class="history-title">${escapeHtml(section.title)}</h2>
                <p>${escapeHtml(section.text)}</p>
                ${sectionSources(section.sources, sources)}
            </section>`).join('')}
        </div>
        ${gallery.length ? `<section class="heritage-gallery-section">
            <h2 class="gallery-title">项目图集</h2>
            <div class="gallery-container">${gallery.map(photo => photoFigure(photo)).join('')}</div>
        </section>` : ''}
        ${detailSection('名录认定', recognitions, recognitionRow)}
        ${detailSection('相关人物', item.people, personRow)}
        ${detailSection('机构与团体', item.organizations, org => `<article>
            <h3>${escapeHtml(org.name)}</h3><p>${escapeHtml(org.role)}</p>
            ${org.description ? `<p>${escapeHtml(org.description)}</p>` : ''}
        </article>`)}
        ${detailSection('相关地域', item.regions, region => `<p>${metadata([regionLabel(region.name), regionLabel(region.role), groups.get(region.group_id)])}</p>`)}
        ${detailSection('文化场所与展演地点', item.places, placeRow)}
        ${item.places?.some(place => ['有参观记录或开放公告', '按场次观演'].includes(place.visit_status))
            ? '<p class="catalog-note">开放时间和演出场次请以场馆最新公告为准。</p>' : ''}
        ${detailSection('相关资讯', item.related_news, news => `<a href="news.html?id=${encodeURIComponent(news.id)}">${escapeHtml(news.title)}</a>`)}
        ${item.sources?.length ? `<details class="catalog-sources">
            <summary>参考资料（${item.sources.length}）</summary>
            <ol>${item.sources.map(source => `<li>${externalLink(source.url, source.title)} ${escapeHtml(source.publisher)}</li>`).join('')}</ol>
        </details>` : ''}
        <a href="non-heritage-list.html" class="back-button">返回名录</a>`;
}

function renderHeritageDetail(item) {
    const container = document.querySelector('.heritage-detail-container');
    document.title = `${item.name} - 陕西非物质文化遗产展示平台`;
    container.innerHTML = catalogBody(item);
    const buttons = [...container.querySelectorAll('.photo-zoom')];
    const images = buttons.map(button => {
        const img = button.querySelector('img');
        return { src: img.src, alt: button.nextElementSibling.textContent || img.alt };
    });
    buttons.forEach((button, index) => {
        button.addEventListener('click', () => {
            const { src, alt } = images[index];
            window.AdvancedLightbox.open(src, alt, images, index);
        });
    });
    loadFavoriteState(item.id);
}

let currentFavoriteState = false;

function updateFavoriteButton() {
    const btn = document.getElementById('favorite-btn');
    if (!btn) return;
    btn.textContent = currentFavoriteState ? '已收藏' : '收藏';
    btn.classList.toggle('is-favorited', currentFavoriteState);
    btn.setAttribute('aria-pressed', String(currentFavoriteState));
}

async function loadFavoriteState(itemId) {
    const button = document.getElementById('favorite-btn');
    try {
        const loggedIn = typeof window.checkLoginStatus === 'function' ? await window.checkLoginStatus() : false;
        if (!loggedIn) {
            currentFavoriteState = false;
            updateFavoriteButton();
            return;
        }
        const response = await window.API.heritage.checkFavoriteStatus(itemId);
        currentFavoriteState = !!(response && response.is_favorited);
    } catch (e) {
        console.error('读取收藏状态失败:', e);
        button.title = '收藏状态读取失败，请刷新后重试';
        return;
    } finally {
        if (!button.title) button.disabled = false;
    }
    updateFavoriteButton();
}

async function toggleFavorite(itemId) {
    const button = document.getElementById('favorite-btn');
    if (!button || button.disabled) return;
    button.disabled = true;
    try {
        const loggedIn = typeof window.checkLoginStatus === 'function' ? await window.checkLoginStatus() : false;
        if (!loggedIn) {
            window.location.href = '/pages/login.html?redirect=' + encodeURIComponent(window.location.pathname + window.location.search);
            return;
        }
        if (currentFavoriteState) {
            await window.API.heritage.removeFavorite(itemId);
            currentFavoriteState = false;
            if (window.notify) window.notify('已取消收藏', 'info');
        } else {
            await window.API.heritage.addFavorite(itemId);
            currentFavoriteState = true;
            if (window.notify) window.notify('已添加到收藏', 'success');
        }
    } catch (e) {
        console.error('收藏操作失败:', e);
        if (window.notify) window.notify('收藏操作失败，请稍后重试', 'error');
    } finally {
        button.disabled = false;
    }
    updateFavoriteButton();
}

// 显示加载中提示
function showLoading() {
    const detailContainer = document.querySelector('.heritage-detail-container');
    if (detailContainer) {
        detailContainer.innerHTML = `
            <div class="loading-indicator">
                <div class="spinner"></div>
                <p>正在加载非遗项目详情...</p>
            </div>
        `;
    }
}

// 隐藏加载中提示
function hideLoading() {
    // 加载完成后，加载提示会被详情内容替换，无需额外操作
}
