// API基础URL - 使用相对路径，适配生产环境
const COMMON_API_BASE_URL = '/api';

// CSRF cookie 读取不依赖页面是否先加载 utils.js：news/policy 等页面只
// 加载 core/api.js，若直接调用 window.getCookie 会在 POST 时抛 TypeError。
function readCsrfCookie(name) {
    if (typeof window.getCookie === 'function') return window.getCookie(name);
    if (document.cookie && document.cookie !== '') {
        const cookies = document.cookie.split(';');
        for (let i = 0; i < cookies.length; i++) {
            const cookie = cookies[i].trim();
            if (cookie.substring(0, name.length + 1) === (name + '=')) {
                return decodeURIComponent(cookie.substring(name.length + 1));
            }
        }
    }
    return null;
}

// 通用API请求函数
async function apiRequest(endpoint, options = {}) {
    const method = (options.method || 'GET').toUpperCase();
    const isFormData = options.body instanceof FormData;

    const headers = {};

    if (!isFormData) {
        headers['Content-Type'] = 'application/json';
    }

    Object.assign(headers, options.headers || {});

    if (['POST', 'PUT', 'PATCH', 'DELETE'].includes(method)) {
        const csrfToken = readCsrfCookie('csrftoken');
        if (csrfToken) {
            headers['X-CSRFToken'] = csrfToken;
        }
    }
    
    const url = `${COMMON_API_BASE_URL}${endpoint}`;

    try {
        const response = await fetch(url, {
            ...options,
            headers,
            credentials: 'include' // 包含cookies以支持session认证
        });
        
        if (!response.ok) {
            let errorData;
            try {
                errorData = await response.json();
            } catch (e) {
                errorData = { detail: '请求失败' };
            }
            
            const error = {
                status: response.status,
                data: errorData
            };
            console.error('API请求失败，抛出错误:', error);
            throw error;
        }
        
        if (response.status === 204) {
            return null;
        }
        
        return await response.json();
    } catch (error) {
        console.error('API请求异常:', error);
        throw error;
    }
}

// 非遗项目相关API
const heritageAPI = {
    getAllItems: async (params = {}) => {
        const buildQueryString = (p) => {
            const query = new URLSearchParams();
            Object.entries(p).forEach(([key, value]) => {
                if (key === 'page' || key === 'page_size') {
                    if (value !== undefined && value !== null) query.append(key, value);
                } else if (value) { // For other filters like level, category, region
                    query.append(key, value);
                }
            });
            return query.toString();
        };

        const queryString = buildQueryString(params);
        const response = await apiRequest(`/items/?${queryString}`);
        if (response && response.results) {
            return response;
        }
        throw new Error('非遗列表接口返回格式不正确');
    },
    
    async getProjectChoices() {
        const choices = [];
        for (let page = 1; ; page++) {
            const { results, count, next } = await this.getAllItems({ page, page_size: 50 });
            for (const { id, name, region } of results) {
                choices.push({ id, name, region });
            }
            if (!next || !results.length || choices.length >= count) return choices;
        }
    },

    getItemDetail: (itemId) => {
        return apiRequest(`/items/${itemId}/`); // Correct path already includes /api via COMMON_API_BASE_URL
    },
    
    getCategories: () => {
        return apiRequest('/items/categories/');
    },
    
    getLevels: () => {
        return apiRequest('/items/levels/');
    },
    
    getRegions: () => {
        return apiRequest('/items/regions/');
    },

    getMap: () => apiRequest('/items/map/'),
    getHomepage: () => apiRequest('/items/homepage/', { cache: 'no-store' }),

    getStats: () => {
        return apiRequest('/items/stats/');
    },
    
    addFavorite: (heritageId) => {
        return apiRequest('/favorites/add/', {
            method: 'POST',
            body: JSON.stringify({ heritage_id: heritageId })
        });
    },
    
    removeFavorite: (heritageId) => {
        return apiRequest('/favorites/remove/', {
            method: 'POST',
            body: JSON.stringify({ heritage_id: heritageId })
        });
    },
    
    checkFavoriteStatus: (heritageId) => {
        return apiRequest(`/favorites/check/?heritage_id=${heritageId}`);
    },
    
    async getUserCollections(ordering = '') {
        const rows = [];
        for (let page = 1; ; page++) {
            const query = new URLSearchParams({ page });
            if (ordering) query.set('sort', ordering);
            const data = await apiRequest(`/favorites/?${query}`);
            if (Array.isArray(data)) return data;
            if (!Array.isArray(data?.results)) throw new Error('收藏列表格式错误');
            rows.push(...data.results);
            if (!data.next || !data.results.length || rows.length >= data.count) return rows;
        }
    }
};

// 浏览计数专用：GET 详情已改为纯读，计数由 POST .../view/ 显式记录。
// 失败返回 null，由调用方保持既有计数展示，不阻塞详情内容。
async function recordContentView(url) {
    const headers = {};
    const csrfToken = readCsrfCookie('csrftoken');
    if (csrfToken) headers['X-CSRFToken'] = csrfToken;
    try {
        const response = await fetch(url, { method: 'POST', headers, credentials: 'include' });
        if (!response.ok) return null;
        const data = await response.json();
        return (Number.isInteger(data.view_count) && data.view_count >= 0) ? data.view_count : null;
    } catch (error) {
        return null;
    }
}

window.API = {
    heritage: heritageAPI,
    recordContentView
};
