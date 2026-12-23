// 通用用户认证脚本

let authCheckPromise = null;
let lastAuthCheck = 0;
const AUTH_CACHE_DURATION = 30000;

/**
 * 把后端 session 用户同步到 localStorage 展示缓存；未登录时移除陈旧缓存。
 * 认证真相始终是 /api/auth/user/（后端 session），localStorage 只作兼容缓存。
 */
function syncLocalUser(user) {
    try {
        if (user && user.id != null) {
            const previous = JSON.parse(localStorage.getItem('user') || '{}') || {};
            const sameUser = String(previous.id) === String(user.id) || previous.username === user.username;
            localStorage.setItem('user', JSON.stringify({
                ...(sameUser ? previous : {}),
                id: user.id,
                username: user.username || previous.username || '',
                email: user.email || previous.email || ''
            }));
        } else {
            localStorage.removeItem('user');
        }
    } catch (error) {
        console.warn('[auth.js] 同步本地用户缓存失败:', error);
    }
}

async function checkBackendAuth(forceRefresh = false) {
    try {
        if (authCheckPromise) {
            return await authCheckPromise;
        }
        
        authCheckPromise = fetch('/api/auth/user/', {
            method: 'GET',
            credentials: 'include'
        }).then(async response => {
            if (response.ok) {
                const userData = await response.json();
                syncLocalUser(userData);
                lastAuthCheck = Date.now();
                return userData;
            } else {
                syncLocalUser(null);
                lastAuthCheck = Date.now();
                return null;
            }
        }).finally(() => {
            authCheckPromise = null;
        });
        
        return await authCheckPromise;
    } catch (error) {
        console.error('[auth.js] Error checking auth:', error);
        authCheckPromise = null;
        return null;
    }
}

/**
 * 解析当前用户头像并发布为页面级共享结果（头像的唯一来源）。
 *
 * 与元素渲染解耦：页面没有 .user-icon 时同样执行——完整工作台与个人中心
 * 简略对话都从这里取同一份头像，不各自再请求一次。结果发布为根节点 CSS
 * 变量，并派发 heritage:user-avatar 事件供晚加载的消费者订阅：
 *   --ph-user-avatar   有头像时为 url("...")，否则 none
 *   --ph-user-initial  无头像时的首字母（带引号，可直接用于 content）
 * 返回有头像时的 URL；空字符串表示应回退首字母。
 */
async function resolveAndPublishUserAvatar(user) {
    let avatarUrl = '';
    const initial = user && user.username ? user.username.charAt(0).toUpperCase() : '';

    // 首字母先落地：头像要等 /api/profile/me/ 回来，先给一个可读的兜底，
    // 免去这段时间里的空头像圈。
    document.documentElement.style.setProperty('--ph-user-avatar', 'none');
    document.documentElement.style.setProperty('--ph-user-initial', JSON.stringify(initial));

    if (user && user.username) {
        try {
            const response = await fetch('/api/profile/me/', {
                method: 'GET',
                credentials: 'include',
                headers: {
                    'Cache-Control': 'no-cache, no-store, must-revalidate',
                    'Pragma': 'no-cache'
                }
            });

            if (response.ok) {
                const userData = await response.json();
                if (userData.profile && userData.profile.avatar) {
                    avatarUrl = userData.profile.avatar;
                    if (typeof AvatarCache !== 'undefined') {
                        avatarUrl = AvatarCache.getCacheBustedUrl(avatarUrl, user.id);
                    } else {
                        if (avatarUrl.startsWith('/media/')) {
                            avatarUrl = window.location.origin + avatarUrl;
                        }
                        const separator = avatarUrl.includes('?') ? '&' : '?';
                        avatarUrl += `${separator}_v=${Date.now()}`;
                    }

                    const userFromStorage = JSON.parse(localStorage.getItem('user')) || {};
                    userFromStorage.avatar = userData.profile.avatar;
                    userFromStorage.id = user.id;
                    localStorage.setItem('user', JSON.stringify(userFromStorage));
                }
            }
        } catch (error) {
            console.error('[auth.js] Error fetching user profile:', error);
        }
    }

    document.documentElement.style.setProperty(
        '--ph-user-avatar', avatarUrl ? `url("${avatarUrl}")` : 'none');
    // 有头像图时把首字母置空：两者共用同一个伪元素槽位，否则字母会压在图上。
    document.documentElement.style.setProperty(
        '--ph-user-initial', JSON.stringify(avatarUrl ? '' : initial));
    window.HeritageUserAvatar = { username: user && user.username ? user.username : '', initial, url: avatarUrl };
    document.dispatchEvent(new CustomEvent('heritage:user-avatar', { detail: window.HeritageUserAvatar }));
    return avatarUrl;
}

async function updateUserIcon() {
    const user = await checkBackendAuth();
    // 先解析并发布共享头像，再渲染图标——图标只是它的一个消费者。
    const avatarUrl = await resolveAndPublishUserAvatar(user);

    const userIcon = document.querySelector('.user-icon');
    if (!userIcon) {
        return;
    }

    if (user && user.username) {
        if (avatarUrl) {
            userIcon.textContent = '';
            userIcon.style.backgroundImage = `url(${avatarUrl})`;
            userIcon.style.backgroundSize = 'cover';
            userIcon.style.backgroundPosition = 'center';
            userIcon.style.backgroundColor = '';
            userIcon.style.color = '';
        } else {
            userIcon.textContent = user.username.charAt(0).toUpperCase();
            userIcon.style.backgroundImage = '';
            userIcon.style.backgroundSize = '';
            userIcon.style.backgroundPosition = '';
            userIcon.style.backgroundColor = '#8c2e2e';
            userIcon.style.color = 'white';
        }

        userIcon.title = `${user.username} (点击查看个人中心)`;
        userIcon.style.borderRadius = '50%';
        userIcon.style.width = '30px';
        userIcon.style.height = '30px';
        userIcon.style.display = 'flex';
        userIcon.style.justifyContent = 'center';
        userIcon.style.alignItems = 'center';
        
        userIcon.onclick = function() {
            const isInPagesDir = window.location.pathname.includes('/pages/');
            const profilePath = isInPagesDir ? 'profile.html' : 'pages/profile.html';
            window.location.href = profilePath;
        };
    } else {
        userIcon.textContent = '👤';
        userIcon.title = '登录/注册';
        userIcon.style.backgroundColor = ''; 
        userIcon.style.color = '';
        userIcon.style.borderRadius = '';
        userIcon.style.width = '';
        userIcon.style.height = '';
        userIcon.style.display = '';
        userIcon.style.justifyContent = '';
        userIcon.style.alignItems = '';
        userIcon.style.backgroundImage = '';
        userIcon.style.backgroundSize = '';
        userIcon.style.backgroundPosition = '';
        
        userIcon.onclick = function() {
            const isInPagesDir = window.location.pathname.includes('/pages/');
            const loginPath = isInPagesDir ? 'login.html' : 'pages/login.html';
            window.location.href = loginPath;
        };
    }
}

/**
 * 获取CSRF Token
 * @param {string} name - Cookie名称
 * @returns {string} - CSRF Token值
 */
function getCsrfToken(name = 'csrftoken') {
    let cookieValue = null;
    if (document.cookie && document.cookie !== '') {
        const cookies = document.cookie.split(';');
        for (let i = 0; i < cookies.length; i++) {
            const cookie = cookies[i].trim();
            if (cookie.substring(0, name.length + 1) === (name + '=')) {
                cookieValue = decodeURIComponent(cookie.substring(name.length + 1));
                break;
            }
        }
    }
    return cookieValue;
}

/** 清理工作台保存在浏览器的未发送草稿与滚动位置。 */
function clearWorkbenchLocalDrafts() {
    try {
        const keys = [];
        for (let i = 0; i < localStorage.length; i += 1) {
            const key = localStorage.key(i);
            if (key && (key.startsWith('heritage-workbench-input-draft:')
                    || key.startsWith('heritage-workbench-scroll:'))) {
                keys.push(key);
            }
        }
        keys.forEach((key) => localStorage.removeItem(key));
        const sessionKeys = [];
        for (let i = 0; i < sessionStorage.length; i += 1) {
            const key = sessionStorage.key(i);
            if (key && key.startsWith('heritage-agent-question-draft:')) {
                sessionKeys.push(key);
            }
        }
        sessionKeys.forEach((key) => sessionStorage.removeItem(key));
    } catch (error) {
        console.warn('[auth.js] 清理本地草稿失败:', error);
    }
}

/** 用户登出。 */
function logout() {
    fetch('/api/auth/logout/', {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': getCsrfToken()
        },
        credentials: 'include'
    })
    .then(response => {
        clearWorkbenchLocalDrafts();
        localStorage.removeItem('user');
        // 无论成功与否，都跳转页面，不再使用localStorage
        window.location.href = window.location.pathname.includes('/pages/') ? '../index.html' : 'index.html';
    })
    .catch(error => {
        console.error('登出错误:', error);
        clearWorkbenchLocalDrafts();
        localStorage.removeItem('user');
        // 即使API调用失败，也跳转页面
        window.location.href = window.location.pathname.includes('/pages/') ? '../index.html' : 'index.html';
    });
}

// 检查登录状态函数
async function checkLoginStatus() {
    const user = await checkBackendAuth();
    return !!user;
}

// 获取当前用户信息
async function getCurrentUser() {
    return await checkBackendAuth();
}

// 将函数暴露到全局window对象
window.updateUserIcon = updateUserIcon;
window.getCsrfToken = getCsrfToken;
window.logout = logout;
window.checkBackendAuth = checkBackendAuth;
window.checkLoginStatus = checkLoginStatus;
window.getCurrentUser = getCurrentUser;

// 页面加载完成后更新用户图标
document.addEventListener('DOMContentLoaded', function() {
    updateUserIcon();
});