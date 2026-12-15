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
    
    // 构建完整URL
    const url = `${COMMON_API_BASE_URL}${endpoint}`;
    
    // 发送请求
    try {
        console.log('发送API请求:', {
            url,
            method: options.method || 'GET',
            headers,
            body: options.body
        });
        
        const response = await fetch(url, {
            ...options,
            headers,
            credentials: 'include' // 包含cookies以支持session认证
        });
        
        console.log('API响应状态:', response.status, response.statusText);
        
        // 检查响应状态
        if (!response.ok) {
            // 尝试解析错误信息
            let errorData;
            try {
                errorData = await response.json();
                console.log('API错误响应数据:', errorData);
            } catch (e) {
                errorData = { detail: '请求失败' };
                console.log('无法解析错误响应，使用默认错误信息');
            }
            
            const error = {
                status: response.status,
                data: errorData
            };
            console.error('API请求失败，抛出错误:', error);
            throw error;
        }
        
        // 检查是否为无内容响应（204）
        if (response.status === 204) {
            console.log('API请求成功，无内容返回 (204)');
            return null;
        }
        
        // 解析响应数据
        const data = await response.json();
        console.log('API请求成功，响应数据:', data);
        return data;
    } catch (error) {
        console.error('API请求异常:', error);
        throw error;
    }
}

// 非遗项目相关API
const heritageAPI = {
    // 获取所有非遗项目（支持分页）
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
        console.log(`[heritageAPI.getAllItems] Request: /items/?${queryString}`);
        
        try {
            const response = await apiRequest(`/items/?${queryString}`);
            
            if (response && response.results) {
                console.log(`[heritageAPI.getAllItems] Success. Items: ${response.results.length}/${response.count}`);
                return response;
            } else {
                console.error('[heritageAPI.getAllItems] API request failed or returned invalid data.');
                return { count: 0, results: [] };
            }
        } catch (error) {
            console.error('[heritageAPI.getAllItems] Error during fetching items:', error);
            return { count: 0, results: [], error: error.message || 'Unknown error' };
        }
    },
    
    // 获取单个非遗项目详情
    getItemDetail: (itemId) => {
        return apiRequest(`/items/${itemId}/`); // Correct path already includes /api via COMMON_API_BASE_URL
    },
    
    // 获取所有类别
    getCategories: () => {
        return apiRequest('/items/categories/');
    },
    
    // 获取所有级别
    getLevels: () => {
        return apiRequest('/items/levels/');
    },
    
    // 获取所有地区
    getRegions: () => {
        return apiRequest('/items/regions/');
    },
    
    // 切换收藏状态
    toggleCollection: (itemId) => {
        return apiRequest(`/items/${itemId}/toggle_collection/`, {
            method: 'POST'
        });
    },
    
    // 添加收藏
    addFavorite: (heritageId) => {
        return apiRequest('/favorites/add/', {
            method: 'POST',
            body: JSON.stringify({ heritage_id: heritageId })
        });
    },
    
    // 取消收藏
    removeFavorite: (heritageId) => {
        return apiRequest('/favorites/remove/', {
            method: 'POST',
            body: JSON.stringify({ heritage_id: heritageId })
        });
    },
    
    // 检查收藏状态
    checkFavoriteStatus: (heritageId) => {
        return apiRequest(`/favorites/check/?heritage_id=${heritageId}`);
    },
    
    // 获取用户收藏
    getUserCollections: () => {
        return apiRequest('/favorites/');
    }
};

// 导出API模块
window.API = {
    heritage: heritageAPI
};
