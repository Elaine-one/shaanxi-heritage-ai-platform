const escapeHtml = (value) => Sanitizer.escapeText(value);
const safeMediaUrl = (value) => Sanitizer.sanitizeMediaURL(value);

// 页面加载完成后执行
document.addEventListener('DOMContentLoaded', function() {
    // 顶部搜索图标：跳到带搜索框的名录页（首页无独立搜索框）
    document.querySelectorAll('.search-icon').forEach(icon => {
        icon.setAttribute('role', 'button');
        icon.setAttribute('tabindex', '0');
        icon.setAttribute('aria-label', '搜索非遗项目');
        const goSearch = () => { window.location.href = '/pages/non-heritage-list.html'; };
        icon.addEventListener('click', goSearch);
        icon.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); goSearch(); }
        });
    });
    // 初始化页面
    initPage();
});

// 初始化页面
async function initPage() {
    try {
        // 更新日期时间
        updateCurrentDate();
        
        // 各模块独立加载，单个接口暂不可用时仍可浏览其他内容。
        initNewsPreview();
        initStats();
        initFeaturedItems(await window.API.heritage.getHomepage().catch(() => null));
    } catch (error) {
        console.error('页面初始化失败:', error);
        if (window.Notify && typeof window.Notify.showErrorMessage === 'function') {
            window.Notify.showErrorMessage('加载数据失败，请刷新页面重试');
        }
    }
}

/**
 * 统计横幅：名录收录按级别（/items/stats/）+ 公开创作作品
 * （/creations/statistics/）。接口失败时保持 '--' 占位，不展示固定数字。
 */
async function initStats() {
    const setText = (id, value) => {
        const el = document.getElementById(id);
        if (el) el.textContent = value;
    };

    const [stats, creations] = await Promise.all([
        window.API.heritage.getStats().catch(() => null),
        fetch('/api/creations/statistics/').then(response => response.ok ? response.json() : null)
            .catch(() => null)
    ]);
    const levels = Array.isArray(stats?.by_level) ? stats.by_level : [];
    const count = level => levels.find(row => row?.level === level)?.count ?? '--';
    setText('stat-total', stats?.total ?? '--');
    setText('stat-national', count('国家级'));
    setText('stat-provincial', count('省级'));
    setText('stat-city', count('市级'));
    setText('stat-creations', creations?.total ?? '--');
}

// 更新当前日期显示
function updateCurrentDate() {
    // 使用统一的日期时间工具模块
    if (window.dateUtils) {
        window.dateUtils.updateDateTimeDisplay('current-date', window.dateUtils.FORMAT.FULL);
    } else {
        // 兼容处理：如果dateUtils模块未加载，使用原始方法
        const dateElement = document.getElementById('current-date');
        if (!dateElement) return;
        
        const now = new Date();
        const options = { 
            year: 'numeric', 
            month: 'long', 
            day: 'numeric', 
            weekday: 'long',
            hour: '2-digit',
            minute: '2-digit'
        };
        
        dateElement.textContent = now.toLocaleDateString('zh-CN', options);
    }
}


function summarizeHeritage(item) {
    const brief = item && (item.brief || item.summary);
    if (brief) return String(brief).trim();
    const text = String((item && item.description) || '').trim();
    if (!text) return '暂无描述';
    const match = text.match(/^[^。！？；.!?;]+[。！？；.!?;]?/);
    let summary = (match ? match[0] : text).trim();
    if (summary.length > 34) summary = summary.slice(0, 34) + '…';
    return summary;
}

function initFeaturedItems(data) {
    const container = document.querySelector('.featured-items');
    if (!container) return;
    if (!Array.isArray(data)) {
        container.innerHTML = '<div class="featured-empty" role="status">推荐项目暂时无法加载</div>';
        return;
    }
    const items = data;
    if (items.length === 0) {
        container.innerHTML = '<div class="featured-empty" role="status">暂无非遗项目数据</div>';
        return;
    }
    container.innerHTML = items.map((item, index) => {
        const name = escapeHtml(item.name || '未命名项目');
        const desc = escapeHtml(summarizeHeritage(item));
        return `<div class="featured-item" data-id="${Number(item.id) || ''}" role="button" tabindex="0">
            <div class="item-image item${index + 1}"></div>
            <h3 class="item-title">${name}</h3>
            <p class="item-desc">${desc}</p>
        </div>`;
    }).join('');
    container.querySelectorAll('.featured-item').forEach((el, index) => {
        const item = items[index];
        const imageElement = el.querySelector('.item-image');
        if (imageElement) {
            const imageUrl = safeMediaUrl(item.main_image_url) || '/static/common/default-heritage.jpg';
            imageElement.style.backgroundImage = `url('${imageUrl}')`;
        }
        const go = () => {
            if (item && item.id) window.location.href = `./pages/heritage-detail.html?id=${encodeURIComponent(item.id)}`;
        };
        el.addEventListener('click', go);
        el.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(); }
        });
    });
}

/** 首页最新资讯预览（空库时展示空状态） */
async function initNewsPreview() {
    const container = document.getElementById('homeNewsItems');
    if (!container) return;
    try {
        const response = await fetch('/api/news/?page=1&page_size=3', { cache: 'no-store' });
        if (!response.ok) throw new Error('加载失败');
        const data = await response.json();
        const items = Array.isArray(data.results) ? data.results : [];
        if (items.length === 0) {
            container.innerHTML = '<div class="news-empty" role="status">暂无资讯</div>';
            return;
        }
        container.innerHTML = items.map(news => `
            <div class="news-item">
                <div class="news-date">${escapeHtml(news.publish_date_formatted || (news.publish_date || '').slice(0, 10))}</div>
                <a class="news-title" href="/pages/news.html?id=${encodeURIComponent(news.id)}">${escapeHtml(news.title || '')}</a>
            </div>
        `).join('');
    } catch (error) {
        console.error('加载首页资讯失败:', error);
        container.innerHTML = '<div class="news-empty" role="status">资讯暂时无法加载</div>';
    }
}
