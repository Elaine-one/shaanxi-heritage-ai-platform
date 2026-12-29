let latestListRequest = 0;

// 分页变量
let currentPage = 1;
const itemsPerPage = 12; // 每页显示12个项目（4列3行）
let actualTotalPages = 1;

// 页面加载完成后执行
    document.addEventListener('DOMContentLoaded', function() {
        // 初始化页面
        initPage();
    });

// 页面初始化
async function initPage() {
    try {
        // 更新日期时间
        updateCurrentDate();
        
        // 加载筛选选项
        await loadFilterOptions();
        

        
        // 加载用户收藏列表
        await loadUserFavorites();
        
        // 设置事件监听器
        setupEventListeners();
        
        // 检查URL参数中是否有搜索关键词
        const urlParams = new URLSearchParams(window.location.search);
        const searchParam = urlParams.get('search');
        
        // 如果URL中有搜索参数，则设置到搜索框中
        if (searchParam) {
            const searchInput = document.getElementById('search-input');
            if (searchInput) {
                searchInput.value = searchParam;
            }
        }
        
        for (const key of ['level', 'category', 'region']) {
            const select = document.getElementById(key + '-filter');
            if (urlParams.has(key)) select.value = urlParams.get(key);
        }
        const page = Number(urlParams.get('page'));
        if (Number.isSafeInteger(page) && page > 0) currentPage = page;
        const level = urlParams.get('highest_level');
        const levelSelect = document.getElementById('level-filter');
        if (level && ['国家级', '省级', '市级', '县级'].includes(level)) {
            levelSelect.add(new Option(`最高为${level}`, `highest:${level}`));
            levelSelect.value = `highest:${level}`;
        }
        window.UnifiedSelect?.refresh();
        // 更新用户头像
        updateUserIcon();
        
        // 直接加载非遗项目数据，不使用本地数据作为备份
        loadHeritageItems();
    } catch (error) {
        console.error('页面初始化失败:', error);
        showErrorMessage('加载数据失败，请刷新页面重试');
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

// 显示错误消息
function showErrorMessage(message) {
    // 使用公共API工具模块显示错误消息
    if (window.Notify && typeof window.Notify.showErrorMessage === 'function') {
        window.Notify.showErrorMessage(message, 'heritage-list');
    } else {
        // 兼容处理：如果 notify.js 未加载，使用原始方法
        const listContainer = document.getElementById('heritage-list');
        if (listContainer) {
            listContainer.innerHTML = `<div class="error-message">${message}</div>`;
        }
    }
}

// 加载筛选选项
async function loadFilterOptions() {
    try {
        // 确保API对象存在
        if (!window.API || !window.API.heritage) {
            console.error('API.heritage 未定义');
            return;
        }
        
        // 并行加载所有选项数据
        // 调用 API.heritage.getLevels() 获取级别信息
        const [categories, levels, regions] = await Promise.all([
            window.API.heritage.getCategories(),
            window.API.heritage.getLevels(), // 重新启用 API.heritage.getLevels()
            window.API.heritage.getRegions()
        ]);
        
        // 填充类别选择器
        const categorySelect = document.getElementById('category-filter');
        categorySelect.innerHTML = '<option value="">全部类别</option>';
        if (Array.isArray(categories)) {
            categories.forEach(category => {
                if (category && typeof category.id !== 'undefined' && typeof category.name !== 'undefined' && String(category.name).trim() !== '') {
                    const option = document.createElement('option');
                    option.value = category.id;
                    option.textContent = category.name;
                    categorySelect.appendChild(option);
                }
            });
        }
        
        // 填充级别选择器
        const levelSelect = document.getElementById('level-filter');
        levelSelect.innerHTML = '<option value="">全部级别</option>';
        // 假设 levels API 返回的是对象数组 {id: 'xxx', name: 'yyy'} 或简单字符串数组
        if (Array.isArray(levels)) {
            levels.forEach(level => {
                const option = document.createElement('option');
                let validOption = false;
                if (typeof level === 'object' && level !== null && typeof level.id !== 'undefined' && typeof level.name !== 'undefined' && String(level.name).trim() !== '') {
                    option.value = level.id;
                    option.textContent = level.name;
                    validOption = true;
                } else if (typeof level === 'string' && level.trim() !== '' && level.toLowerCase() !== 'undefined') {
                    option.value = level;
                    option.textContent = level;
                    validOption = true;
                }
                if (validOption) {
                    levelSelect.appendChild(option);
                }
            });
        }
        levelSelect.disabled = false; // 启用选择器
        
        document.getElementById('categoryCount').textContent = categories.length;
        document.getElementById('regionCount').textContent = regions.length;
        // 填充地区选择器
        const regionSelect = document.getElementById('region-filter');
        regionSelect.innerHTML = '<option value="">全部地区</option>';
        if (Array.isArray(regions)) {
            regions.forEach(region => {
                if (region && typeof region.id !== 'undefined' && typeof region.name !== 'undefined' && String(region.name).trim() !== '') {
                    const option = document.createElement('option');
                    option.value = region.id;
                    option.textContent = region.name;
                    regionSelect.appendChild(option);
                }
            });
        }
    } catch (error) {
        console.error('加载筛选选项失败:', error);
        throw error;
    }
}

// 输入搜索与立即筛选共享计时器，确认查询时取消尚未触发的搜索。
let pendingSearch;
function setupEventListeners() {
    function applyFilters() {
        clearTimeout(pendingSearch);
        currentPage = 1;
        loadHeritageItems();
    }
    for (const id of ['level-filter', 'category-filter', 'region-filter']) {
        document.getElementById(id).addEventListener('change', applyFilters);
    }
    const searchInput = document.getElementById('search-input');
    searchInput.addEventListener('input', () => {
        clearTimeout(pendingSearch);
        pendingSearch = setTimeout(applyFilters, 300);
    });
    searchInput.addEventListener('keydown', event => {
        if (event.key === 'Enter' && !event.isComposing) applyFilters();
    });
    document.getElementById('search-btn').addEventListener('click', applyFilters);

    // 分页按钮事件
    document.getElementById('first-page').addEventListener('click', () => {
        if (currentPage > 1) {
            currentPage = 1;
            loadHeritageItems();
        }
    });
    
    document.getElementById('prev-page').addEventListener('click', () => {
        if (currentPage > 1) {
            currentPage--;
            loadHeritageItems();
        }
    });
    
    document.getElementById('next-page').addEventListener('click', () => {
        const totalPages = parseInt(document.getElementById('total-pages').textContent);
        if (currentPage < totalPages) {
            currentPage++;
            loadHeritageItems();
        }
    });
    
    document.getElementById('last-page').addEventListener('click', () => {
        const totalPages = parseInt(document.getElementById('total-pages').textContent);
        if (currentPage < totalPages) {
            currentPage = totalPages;
            loadHeritageItems();
        }
    });
    
    document.getElementById('go-page').addEventListener('click', goToInputPage);
    
    document.getElementById('page-input').addEventListener('keypress', (e) => {
        if (e.key === 'Enter') {
            goToInputPage();
        }
    });
}

// 跳转到输入的页码
function goToInputPage() {
    const pageInput = document.getElementById('page-input');
    const pageNumber = parseInt(pageInput.value);
    
    // 获取总页数
    const totalPages = parseInt(document.getElementById('total-pages').textContent);
    
    if (pageNumber >= 1 && pageNumber <= totalPages) {
        currentPage = pageNumber;
        loadHeritageItems();
    } else {
        // 输入无效，重置为当前页
        pageInput.value = currentPage;
        alert(`请输入有效的页码 (1-${totalPages})`);
    }
}

// 加载非遗项目数据
async function loadHeritageItems() {
    const request = ++latestListRequest;
    const listContainer = document.getElementById('heritage-list');
    // 待新结果可展示时再替换旧卡片，避免滚动位置随空列表瞬间塌缩。
    listContainer.setAttribute('aria-busy', 'true');
    
    try {
        // 获取筛选条件
        const levelFilter = document.getElementById('level-filter').value;
        const categoryFilter = document.getElementById('category-filter').value;
        const regionFilter = document.getElementById('region-filter').value;
        
        const searchText = document.getElementById('search-input').value.trim();
        const params = {
            page: currentPage,
            page_size: itemsPerPage
        };
        
        if (levelFilter.startsWith('highest:')) params.highest_level = levelFilter.slice(8);
        else if (levelFilter && levelFilter !== '全部') params.level = levelFilter;
        if (categoryFilter && categoryFilter !== '全部') params.category = categoryFilter;
        if (regionFilter && regionFilter !== '全部') params.region = regionFilter;
        
        // 确保搜索关键词正确传递 - 只使用search参数
        if (searchText) {
            params.search = searchText; // 使用标准的search参数
        }
        
        
        const response = await window.API.heritage.getAllItems(params);
        if (request !== latestListRequest) return;
        if (!response || !response.results) {
            throw new Error('API响应格式不正确');
        }

        // 更新实际总页数
        // 严格使用API返回的count字段
        if (response && typeof response.count === 'number') {
            actualTotalPages = Math.max(1, Math.ceil(response.count / itemsPerPage));
            document.getElementById('totalCount').textContent = response.count;
            const locationParams = new URLSearchParams(params);
            if (currentPage === 1) locationParams.delete('page');
            locationParams.delete('page_size');
            const query = locationParams.toString();
            history.replaceState(null, '', location.pathname + (query ? '?' + query : ''));
            if (currentPage > actualTotalPages) {
                currentPage = actualTotalPages;
            }
        } else {
            console.error('API响应缺少count字段');
            throw new Error('分页数据不完整');
        }
        
        const itemsToDisplay = Array.isArray(response.results) ? response.results.slice(0, itemsPerPage) : [];
        
        updatePagination(); // 调用时不传 response，让它使用全局 currentPage 和 actualTotalPages
        renderHeritageList(itemsToDisplay);

    } catch (error) {
        if (request !== latestListRequest) return;
        console.error('加载非遗项目失败:', error);
        
        if (error.status === 404 && currentPage > 1) {
            // 深链接可能指向已经不存在的页，仅回到首页重试一次。
            currentPage = 1;
            return loadHeritageItems();
        }
        listContainer.innerHTML = '<div class="error-message">暂时无法加载项目，请稍后重试。</div>';
    } finally {
        if (request === latestListRequest) listContainer.removeAttribute('aria-busy');
    }
}

// 更新分页控件
function updatePagination() {
    document.querySelector('.pagination').hidden = actualTotalPages <= 1;
    const currentPageDisplay = document.getElementById('current-page');
    const totalPagesDisplay = document.getElementById('total-pages');
    const pageInput = document.getElementById('page-input');

    if (currentPageDisplay) currentPageDisplay.textContent = currentPage;
    if (totalPagesDisplay) totalPagesDisplay.textContent = actualTotalPages; 
    if (pageInput) {
        pageInput.value = currentPage;
        pageInput.max = actualTotalPages; 
    }

    updatePaginationButtons();
}

// 更新分页按钮状态
function updatePaginationButtons() {
    const prevButton = document.getElementById('prev-page');
    const nextButton = document.getElementById('next-page');
    const pageInput = document.getElementById('page-input');
    const jumpButton = document.getElementById('go-page');
    document.getElementById('first-page').disabled = currentPage <= 1;
    document.getElementById('last-page').disabled = currentPage >= actualTotalPages;

    if (prevButton) prevButton.disabled = currentPage <= 1;
    if (nextButton) nextButton.disabled = currentPage >= actualTotalPages;
    
    if (pageInput) {
        pageInput.min = 1;
        pageInput.max = actualTotalPages;
        pageInput.disabled = actualTotalPages <= 1;
    }

    if (jumpButton) {
        jumpButton.disabled = actualTotalPages <= 1;
    }
}

function renderHeritageList(items) {
    const listContainer = document.getElementById('heritage-list');
    if (!items || items.length === 0) {
        listContainer.innerHTML = '<div class="no-results">没有找到符合条件的非遗项目</div>';
        return;
    }
    
    const cards = items.map(createHeritageItem);
    
    // 添加列表消息
    const messageDiv = document.createElement('div');
    messageDiv.className = 'list-message';
    messageDiv.textContent = actualTotalPages === 1 ? `共 ${items.length} 个项目`
        : `当前页显示 ${items.length} 个项目（共${actualTotalPages}页）`;
    listContainer.replaceChildren(...cards, messageDiv);
}

// 创建非遗项目元素
// Helper function to get displayable string or a default value
function getDisplayableString(value, defaultValue = '未知') {
    // 处理对象类型的值（API返回的格式）
    if (value && typeof value === 'object' && value !== null) {
        // 如果有name属性，优先使用name
        if (typeof value.name === 'string' && value.name.trim() !== '') {
            return value.name.trim();
        }
        // 如果没有name但有id属性
        if (typeof value.id === 'string' && value.id.trim() !== '') {
            return value.id.trim();
        }
    }
    // 处理字符串类型的值（本地数据的格式）
    if (value && typeof value === 'string' && value.trim() !== '' && value.toLowerCase() !== 'undefined') {
        return value.trim();
    }
    return defaultValue;
}

// 切换收藏状态功能
async function addToFavorites(itemId) {
    const loggedIn = typeof window.checkLoginStatus === 'function'
        ? await window.checkLoginStatus()
        : false;
    if (!loggedIn) {
        showLoginPrompt();
        return;
    }

    try {
        const button = document.querySelector(`.favorite-btn[data-project-id="${itemId}"]`);
        const isFavorited = button && button.classList.contains('favorited');
        
        if (isFavorited) {
            await window.API.heritage.removeFavorite(itemId);
            // 更新缓存
            userFavoritesCache = userFavoritesCache.filter(id => id !== parseInt(itemId));
            if (button) {
                button.classList.remove('favorited');
                button.setAttribute('aria-pressed', 'false');
                button.title = '收藏';
            }
            showToast('已取消收藏');
        } else {
            const result = await window.API.heritage.addFavorite(itemId);
            // 更新缓存
            if (!userFavoritesCache.includes(parseInt(itemId))) userFavoritesCache.push(parseInt(itemId));
            if (button) {
                button.classList.add('favorited');
                button.setAttribute('aria-pressed', 'true');
                button.title = '取消收藏';
            }
            showToast('已添加到收藏');
        }
    } catch (error) {
        console.error('收藏操作失败:', error);
        showToast(error.message || '操作失败，请稍后重试');
    }
}

// 显示提示消息
function showToast(message) {
    // 创建临时提示
    const toast = document.createElement('div');
    toast.className = 'toast-message';
    toast.textContent = message;
    toast.style.cssText = `
        position: fixed;
        top: 20px;
        left: 50%;
        transform: translateX(-50%);
        background: rgba(0, 0, 0, 0.8);
        color: white;
        padding: 12px 24px;
        border-radius: 8px;
        z-index: 10000;
        animation: fadeIn 0.3s ease;
    `;
    document.body.appendChild(toast);
    
    setTimeout(() => {
        toast.style.animation = 'fadeOut 0.3s ease';
        setTimeout(() => toast.remove(), 300);
    }, 2000);
}

/**
 * 显示登录提示
 */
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

// 用户收藏列表缓存
let userFavoritesCache = [];

// 加载用户收藏列表
async function loadUserFavorites() {
    const loggedIn = typeof window.checkLoginStatus === 'function'
        ? await window.checkLoginStatus()
        : false;
    if (!loggedIn) {
        userFavoritesCache = [];
        return;
    }
    
    try {
        if (window.API && window.API.heritage && window.API.heritage.getUserCollections) {
            const favorites = await window.API.heritage.getUserCollections();
            const list = Array.isArray(favorites) ? favorites : (favorites && Array.isArray(favorites.results) ? favorites.results : []);
            userFavoritesCache = list.map(f => {
                if (typeof f === 'number') return f;
                if (f && f.heritage && f.heritage.id != null) return Number(f.heritage.id);
                if (f && f.heritage_id != null) return Number(f.heritage_id);
                return NaN;
            }).filter(id => !Number.isNaN(id));
        }
    } catch (error) {
        console.error('加载用户收藏列表失败:', error);
        userFavoritesCache = [];
        showToast('加载收藏状态失败，请稍后重试');
    }
}

// 检查项目是否已收藏
function isItemFavorited(itemId) {
    return userFavoritesCache.includes(parseInt(itemId));
}

function createHeritageItem(item) {
    const itemElement = document.createElement('div');
    itemElement.className = 'heritage-item';
    
    const imageUrl = Sanitizer.sanitizeMediaURL(item.main_image_url) || '/static/common/default-heritage.jpg';
    // 获取正确的级别、类别和地区信息
    const levelName = getDisplayableString(item.level, '未知级别');
    const categoryName = getDisplayableString(item.category, '未知类别');
    const regionName = getDisplayableString(item.region, '未知地区');
    
    // 检查是否已收藏
    const isFavorited = isItemFavorited(item.id);
    const favoriteTitle = isFavorited ? '取消收藏' : '收藏';
    const favoriteClass = isFavorited ? 'favorited' : '';
    
    // 设置HTML内容
    itemElement.innerHTML = `
        <div class="heritage-image-container">
            <img src="${imageUrl}" alt="${Sanitizer.escapeText(item.name)}" class="heritage-image" loading="lazy">
            <button class="favorite-btn ${favoriteClass}" data-project-id="${item.id}" title="${favoriteTitle}" aria-pressed="${isFavorited}">
                <svg width="19" height="19" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2" stroke-linejoin="round" aria-hidden="true">
                    <path d="M5 4q0-2 2-2h10q2 0 2 2v18l-7-5-7 5Z"/>
                </svg>
            </button>
        </div>
        <div class="heritage-content">
            <h3 class="heritage-title">${Sanitizer.escapeText(item.name)}</h3>
            <div class="heritage-tags">
                <span class="heritage-tag heritage-level">${Sanitizer.escapeText(levelName)}</span>
                <span class="heritage-tag heritage-category">${Sanitizer.escapeText(categoryName)}</span>
            </div>
            <div class="heritage-region">
                <svg width="14" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
                    <path d="M20 10c0 5-8 12-8 12S4 15 4 10a8 8 0 1 1 16 0Z"/><circle cx="12" cy="10" r="3"/>
                </svg>${Sanitizer.escapeText(regionName)}</div>
            <a href="heritage-detail.html?id=${item.id || ''}" class="view-details">查看详情 →</a>
        </div>
    `;
    
    itemElement.querySelector('.favorite-btn').addEventListener('click', async event => {
        const button = event.currentTarget;
        button.disabled = true;
        try {
            await addToFavorites(item.id);
        } finally {
            button.disabled = false;
        }
    });
    // 添加点击事件
    itemElement.addEventListener('click', function(e) {
        if (!e.target.classList.contains('view-details') && !e.target.closest('.favorite-btn')) {
            if (item.id && item.id > 0) {
                window.location.href = `heritage-detail.html?id=${item.id}`;
            } else {
                console.warn('无效的项目ID:', item.id);
            }
        }
    });
    
    return itemElement;
}

// 更新用户头像
// updateUserIcon函数已在auth.js中定义，无需重复定义
