/**
 * 非遗数据 API 兼容层。
 *
 * 历史原因这里曾与 core/api.js 重复实现了一套非遗/收藏请求。现在统一委托
 * 给 core/api.js 的 window.API.heritage（单一请求/CSRF/错误处理实现），本文件
 * 只保留仍被页面使用的兼容别名与地图辅助函数。全部实现封装在 IIFE 内，
 * 只显式暴露约定入口，避免顶层通用名覆盖 core/auth.js 的会话函数。
 */
(function () {
    'use strict';

    const HERITAGE_SPECIFIC_API_BASE_URL = '/api/';

    /** 获取地图配置信息（含百度地图 AK） */
    function getMapConfig() {
        return fetch(`${HERITAGE_SPECIFIC_API_BASE_URL}map/config/`)
            .then(response => response.json())
            .then(data => {
                if (data && data.bmap_ak) return data;
                console.warn('获取的地图配置数据不完整');
                throw new Error('地图配置数据不完整');
            });
    }

    function coreHeritage() {
        if (window.API && window.API.heritage) return window.API.heritage;
        throw new Error('核心 API 未加载（缺少 core/api.js）');
    }

    async function readCurrentUser() {
        if (typeof window.checkBackendAuth === 'function') {
            try {
                return await window.checkBackendAuth();
            } catch (error) {
                console.error('检查登录状态失败:', error);
                return null;
            }
        }
        try {
            const response = await fetch('/api/auth/user/', { method: 'GET', credentials: 'include' });
            if (!response.ok) return null;
            return await response.json();
        } catch (error) {
            console.error('检查登录状态失败:', error);
            return null;
        }
    }

    async function isUserLoggedIn() {
        return Boolean(await readCurrentUser());
    }

    async function getCurrentUserId() {
        const user = await readCurrentUser();
        return user && (user.userId || user.id) ? (user.userId || user.id) : null;
    }

    function emitFavoriteChanged(heritageId, action) {
        if (window.heritageEvents) {
            window.heritageEvents.emit('favoriteChanged', { id: heritageId, action });
        }
    }

    async function addFavorite(heritageId) {
        const result = await coreHeritage().addFavorite(heritageId);
        emitFavoriteChanged(heritageId, 'add');
        return result;
    }

    async function removeFavorite(heritageId) {
        const result = await coreHeritage().removeFavorite(heritageId);
        emitFavoriteChanged(heritageId, 'remove');
        return result;
    }

    async function checkFavoriteStatus(heritageId) {
        const data = await coreHeritage().checkFavoriteStatus(heritageId);
        return Boolean(data && data.is_favorited);
    }

    async function getUserFavorites() {
        const data = await coreHeritage().getUserCollections();
        if (Array.isArray(data)) return data;
        return data && Array.isArray(data.results) ? data.results : [];
    }

    function loadHeritageData(filters = {}) {
        return coreHeritage().getAllItems(filters);
    }

    window.getMapConfig = getMapConfig;
    if (!window.heritageAPI) {
        window.heritageAPI = {};
    }
    window.heritageAPI.addFavorite = addFavorite;
    window.heritageAPI.removeFavorite = removeFavorite;
    window.heritageAPI.checkFavoriteStatus = checkFavoriteStatus;
    window.heritageAPI.getUserFavorites = getUserFavorites;
    window.heritageAPI.getAllItems = loadHeritageData;
    window.heritageAPI.isUserLoggedIn = isUserLoggedIn;
    window.heritageAPI.getCurrentUserId = getCurrentUserId;

    // 事件系统实现
    if (!window.heritageEvents) {
        window.heritageEvents = {
            listeners: {},
            on: function (event, callback) {
                if (!this.listeners[event]) {
                    this.listeners[event] = [];
                }
                this.listeners[event].push(callback);
            },
            emit: function (event, data) {
                if (this.listeners[event]) {
                    this.listeners[event].forEach(callback => callback(data));
                }
            }
        };
    }

    function updateFavoriteButtonsState() {
        const collectButtons = document.querySelectorAll('.collect-btn');
        collectButtons.forEach(button => {
            const itemId = parseInt(button.dataset.id);
            if (!isNaN(itemId)) {
                checkFavoriteStatus(itemId)
                    .then(isFavorited => {
                        button.classList.toggle('collected', isFavorited);
                        button.innerHTML = isFavorited
                            ? '<i class="fa-solid fa-heart"></i>'
                            : '<i class="fa-regular fa-heart"></i>';
                    })
                    .catch(error => {
                        console.error('更新收藏按钮状态失败:', error);
                    });
            }
        });
    }

    window.heritageEvents.on('favoriteChanged', function () {
        updateFavoriteButtonsState();
        if (window.updateCollectionButtonsState) {
            window.updateCollectionButtonsState();
        }
    });

    /** 获取地图统计数据（后端暂无对应端点：可达时返回 JSON 404 并原样传给 callback；仅网络或解析异常时回调 null）。 */
    function loadMapStatistics(callback) {
        fetch(`${HERITAGE_SPECIFIC_API_BASE_URL}map/statistics/`)
            .then(response => response.json())
            .then(data => {
                if (typeof callback === 'function') callback(data);
            })
            .catch(error => {
                console.error('获取地图统计数据失败:', error);
                if (typeof callback === 'function') callback(null);
            });
    }

    // 图片资源管理
    const heritageImages = {
        defaultImage: '/static/common/default-heritage.jpg',
        getMainImageUrl: function (heritage) {
            if (heritage.main_image_url) {
                return heritage.main_image_url;
            }
            return this.defaultImage;
        },
        getAllImageUrls: function (heritage) {
            if (heritage.gallery_image_urls && heritage.gallery_image_urls.length > 0) {
                return heritage.gallery_image_urls;
            }
            if (heritage.main_image_url) {
                return [heritage.main_image_url];
            }
            return [this.defaultImage];
        }
    };

    window.loadMapStatistics = loadMapStatistics;
    window.heritageImages = heritageImages;

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = {
            getMapConfig,
            loadHeritageData,
            loadMapStatistics,
            heritageImages,
            isUserLoggedIn,
            getCurrentUserId,
            addFavorite,
            removeFavorite,
            checkFavoriteStatus,
            getUserFavorites
        };
    }
})();
