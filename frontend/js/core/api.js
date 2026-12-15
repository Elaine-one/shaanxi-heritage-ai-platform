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
        const response = await fetch(url, {
            ...options,
            headers,
            credentials: 'include' // 包含cookies以支持session认证
        });
        
        // 检查响应状态
        if (!response.ok) {
            // 尝试解析错误信息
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
        
        // 检查是否为无内容响应（204）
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
        const response = await apiRequest(`/items/?${queryString}`);
        if (response && response.results) {
            return response;
        }
        throw new Error('非遗列表接口返回格式不正确');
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
