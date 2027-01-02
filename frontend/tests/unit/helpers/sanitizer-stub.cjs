// 测试用的 Sanitizer 轻量替身：行为与 frontend/js/core/sanitizer.js 的
// escapeText / sanitizeMediaURL / sanitizeExternalURL 一致，避免在 Node VM 中
// 依赖浏览器 DOM。页面脚本在浏览器中加载真实 sanitizer.js。
const escapeText = value => String(value == null ? '' : value).replace(/[&<>"']/g, ch => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[ch]));

const sanitizeMediaURL = value => {
    const url = String(value || '').trim();
    if (!url) return '';
    if (/^https?:\/\//i.test(url) || url.startsWith('/')) return escapeText(url);
    return '';
};

const sanitizeExternalURL = value => {
    const url = String(value || '').trim();
    return /^https?:\/\//i.test(url) ? url : '';
};

module.exports = {
    escapeHTML: escapeText,
    escapeText,
    sanitizeMediaURL,
    sanitizeExternalURL,
    sanitizeRichHTML: html => escapeText(html),
};
