const escapeHtml = (value) => Sanitizer.escapeText(value);
const safeMediaUrl = (value) => Sanitizer.sanitizeMediaURL(value);

// API会通过apiUtils在DOMContentLoaded事件中自动初始化
// 此处无需额外初始化

// 分页变量
let currentPage = 1;
const itemsPerPage = 12; // 每页显示12个项目（4列3行）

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
        
        // 加载非遗数据
        const data = await loadHeritageData();
        
        // 初始化推荐位
        initFeaturedItems(data);

        // 首页资讯预览（无数据时展示空状态）
        initNewsPreview();

        // 初始化搜索
        initSearch(data);
        
        // 初始化地图
        initMap(data);
    } catch (error) {
        console.error('页面初始化失败:', error);
        window.apiUtils.showErrorMessage('加载数据失败，请刷新页面重试');
    }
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

// 使用全局api-utils中的showErrorMessage函数

/**
 * 加载非遗数据
 * @returns {Promise<Array>} 非遗数据数组
 */
async function loadHeritageData() {
    console.log('[loadHeritageData] window.API:', window.API);
    try {
        // 确保API对象存在
        if (!window.API || !window.API.heritage || !window.API.heritage.getAllItems) {
            console.error('API.heritage.getAllItems 未定义');
            return [];
        }
        
        // 尝试从API获取数据
        const response = await window.API.heritage.getAllItems();
        return response.results || [];
    } catch (error) {
        console.error('API调用失败:', error);
        throw error;
    }
}

/**
 * 初始化搜索功能
 * @param {Array} data 非遗数据
 */
function initSearch(data) {
    const searchInput = document.getElementById('search-input');
    const searchButton = document.getElementById('search-button');
    
    if (!searchInput || !searchButton) return;
    
    // 搜索按钮点击事件
    searchButton.addEventListener('click', () => {
        performSearch(searchInput.value, data);
    });
    
    // 输入框回车事件
    searchInput.addEventListener('keypress', (e) => {
        if (e.key === 'Enter') {
            performSearch(searchInput.value, data);
        }
    });
}

/**
 * 执行搜索
 * @param {string} query 搜索关键词
 * @param {Array} data 非遗数据
 */
function performSearch(query, data) {
    if (!query.trim()) {
        alert('请输入搜索关键词');
        return;
    }
    
    // 将搜索关键词添加到URL参数
    const searchParams = new URLSearchParams();
    searchParams.set('search', query.trim());
    
    // 跳转到列表页面，修复路径问题
    window.location.href = `../pages/non-heritage-list.html?${searchParams.toString()}`;
}

/**
 * 初始化地图
 * @param {Array} data 非遗数据
 */
function initMap(data) {
    const mapContainer = document.getElementById('map-preview');
    if (!mapContainer) return;
    
    // 地图初始化代码...
    
    // 添加查看完整地图按钮点击事件
    const viewMapButton = document.getElementById('view-full-map');
    if (viewMapButton) {
        viewMapButton.addEventListener('click', () => {
            window.location.href = '../pages/heritage-map.html';
        });
    }
}

/**
 * 初始化首页推荐位：直接使用列表接口返回的前三个项目；
 * 空库时展示空状态，不再按硬编码 ID 逐个请求详情。
 * @param {Array} data 非遗数据
 */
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
    const items = Array.isArray(data) ? data.slice(0, 3) : [];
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
            const raw = item.main_image_url
                || (Array.isArray(item.gallery_image_urls) && item.gallery_image_urls[0])
                || '/static/common/default-heritage.jpg';
            const imageUrl = safeMediaUrl(/^https?:\/\//i.test(raw) || raw.startsWith('/media/')
                ? raw : `/media/${String(raw).replace(/^media\//, '')}`) || '/static/common/default-heritage.jpg';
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
                <div class="news-title">${escapeHtml(news.title || '')}</div>
            </div>
        `).join('');
    } catch (error) {
        console.error('加载首页资讯失败:', error);
        container.innerHTML = '<div class="news-empty" role="status">暂无资讯</div>';
    }
}

/**
 * 初始化分类展示 (占位符)
 * @param {Array} data 非遗数据
 */
function initCategoryDisplay(data) {
    console.log('初始化分类展示 (未实现)', data.length);
    // 在这里添加根据数据动态生成分类展示区域的代码
}
