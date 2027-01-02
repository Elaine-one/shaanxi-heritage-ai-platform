/* 已保存 Artifact 下载：宿主拥有认证和下载，报告不获得同源权限。 */
(function () {
    'use strict';
    function filenameFromDisposition(value) {
        var match = /filename\*=UTF-8''([^;]+)/i.exec(value || '');
        if (match) {
            try { return decodeURIComponent(match[1]); } catch (_) { /* 兼容非标准响应。 */ }
        }
        match = /filename="([^"]+)"/i.exec(value || '');
        return match ? match[1] : '非遗旅行攻略.html';
    }
    function isArtifactUrl(url) { return /^\/api\/v1\/artifacts\/[^/?#]+\/content$/.test(url); }
    async function saveReport(url, signal, isDisposed) {
        if (!isArtifactUrl(url)) throw new Error('报告地址无效');
        var response = await fetch(url + '?download=1', { credentials: 'include', signal: signal });
        if (!response.ok || !/^text\/html\b/i.test(response.headers.get('Content-Type') || '')) {
            throw new Error('报告暂时无法下载，请刷新后重试。');
        }
        var content = await response.text();
        if (!content.trim()) throw new Error('报告正文为空，请重试。');
        if (isDisposed && isDisposed()) return false;
        var objectUrl = URL.createObjectURL(new Blob([content], { type: 'text/html;charset=utf-8' }));
        var link = document.createElement('a');
        link.href = objectUrl;
        link.download = filenameFromDisposition(response.headers.get('Content-Disposition'));
        document.body.appendChild(link);
        link.click();
        link.remove();
        window.setTimeout(function () { URL.revokeObjectURL(objectUrl); }, 4000);
        return true;
    }
    function bindLink(link) {
        var url = String(link.getAttribute('href') || '').replace(/\?download=1$/, '');
        if (!isArtifactUrl(url)) return;
        var busy = false;
        var label = link.textContent;
        link.addEventListener('click', async function (event) {
            event.preventDefault();
            if (busy) return;
            busy = true;
            link.setAttribute('aria-disabled', 'true');
            link.textContent = '正在下载…';
            var controller = new AbortController();
            var timer = window.setTimeout(function () { controller.abort(); }, 30000);
            try {
                await saveReport(url, controller.signal);
                link.textContent = label;
            } catch (_) {
                link.textContent = '下载失败，重试';
            } finally {
                window.clearTimeout(timer);
                busy = false;
                link.removeAttribute('aria-disabled');
            }
        });
    }
    function bind(frame, url, title) {
        if (!isArtifactUrl(url)) return function () {};
        var words = new Uint32Array(4);
        window.crypto.getRandomValues(words);
        var token = Array.from(words).map(function (n) { return n.toString(16); }).join('-');
        var bar = document.createElement('div');
        bar.className = 'report-download-bar';
        var button = document.createElement('button');
        button.type = 'button';
        button.className = 'ph-plan-button is-secondary';
        button.textContent = '下载已保存 HTML';
        var status = document.createElement('span');
        status.setAttribute('role', 'status');
        status.setAttribute('aria-live', 'polite');
        bar.appendChild(button);
        bar.appendChild(status);
        frame.parentNode.insertBefore(bar, frame);
        var controller = null;
        var disposed = false;
        async function download() {
            if (controller || disposed) return;
            controller = new AbortController();
            var timer = window.setTimeout(function () { controller && controller.abort(); }, 30000);
            button.disabled = true;
            status.textContent = '正在读取已保存报告…';
            try {
                if (!await saveReport(url, controller.signal, function () { return disposed; })) return;
                status.textContent = '已触发下载，请查看浏览器下载列表。';
            } catch (error) {
                if (!disposed) status.textContent = '下载未完成，请检查登录状态或网络后重试。';
            } finally {
                window.clearTimeout(timer);
                controller = null;
                button.disabled = false;
            }
        }
        function loaded() {
            frame.contentWindow.postMessage({ type: 'heritage-report-session', token: token }, '*');
        }
        function message(event) {
            var body = event.data;
            if (event.source !== frame.contentWindow || !body || typeof body !== 'object'
                    || Object.keys(body).length !== 2 || body.type !== 'heritage-report-download'
                    || body.token !== token) return;
            download();
        }
        frame.addEventListener('load', loaded);
        window.addEventListener('message', message);
        button.addEventListener('click', download);
        return function () {
            disposed = true;
            if (controller) controller.abort();
            frame.removeEventListener('load', loaded);
            window.removeEventListener('message', message);
            bar.remove();
        };
    }
    window.HeritageReportDownload = { bind: bind, bindLink: bindLink, filenameFromDisposition: filenameFromDisposition };
})();
