/* 已保存 Artifact 下载：宿主拥有认证和下载，报告不获得同源权限。 */
(function () {
    'use strict';
    function bind(frame, url, title) {
        if (!/^\/api\/v1\/artifacts\/[^/?#]+\/content$/.test(url)) return function () {};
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
                var response = await fetch(url, { credentials: 'include', signal: controller.signal });
                if (!response.ok || !/^text\/html\b/i.test(response.headers.get('Content-Type') || '')) {
                    throw new Error('报告暂时无法下载，请刷新后重试。');
                }
                var content = await response.text();
                if (!content.trim()) throw new Error('报告正文为空，请重试。');
                if (disposed) return;
                var objectUrl = URL.createObjectURL(new Blob([content], { type: 'text/html;charset=utf-8' }));
                var link = document.createElement('a');
                link.href = objectUrl;
                link.download = (title || '陕西非遗行程').replace(/[\\/:*?"<>|\x00-\x1f]/g, '_').slice(0, 80) + '.html';
                document.body.appendChild(link);
                link.click();
                link.remove();
                window.setTimeout(function () { URL.revokeObjectURL(objectUrl); }, 4000);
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
    window.HeritageReportDownload = { bind: bind };
})();
