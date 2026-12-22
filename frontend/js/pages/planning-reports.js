/*
 * 我的规划列表与报告内嵌预览（canonical /api/v1）。
 *
 * 绑定 [data-ph-reports-panel="1"]。宿主是完整工作台左栏
 * （agent-workbench.html「我的规划」折叠区）——个人中心简略入口不承载
 * 规划写入与已保存列表。报告经 planning-draft.js 以新标签打开同一直出
 * URL，不引入第二套预览 UI。列表数据来自 owner-scoped
 * GET /plans（仅本人规划、已删除 Thread 不入列，可含尚未生成报告的
 * 规划）；报告正文经
 * GET /artifacts/{id}/content 直出（服务端 nosniff/CSP/no-store，
 * 网关对 text/html 补 XFO SAMEORIGIN）。列表也会包含只有工作稿、尚未
 * 生成报告的规划：无报告行显示「尚未生成攻略」占位，不渲染查看/下载
 * 等报告入口，不生成指向未定义 Artifact 的链接。
 *
 * 安全边界：服务端字段一律 createElement/textContent 渲染，不使用
 * innerHTML；iframe 挂载固定 sandbox="allow-scripts"（ 起放行脚本
 * 以支撑报告内交互；**不带 allow-same-origin**，文档源仍为不透明源，
 * 配合响应头按内容哈希放行的那一段脚本构成双层边界）；src 仅由本模块
 * 用 encodeURIComponent 的 artifact_id 拼出同源 /api/v1 路径；不把
 * 列表正文写入 localStorage；摘要不可用（summary_available=false）或
 * 无报告引用的行如实呈现，不编造数据。
 */
(function () {
    'use strict';

    var API_BASE = '/api/v1';
    var PAGE_SIZE = 20;
    var FRAME_SANDBOX = 'allow-scripts';

    function userErrorText(error, fallback) {
        if (window.C71NoticeCopy && window.C71NoticeCopy.errorText) {
            return window.C71NoticeCopy.errorText(error, fallback || '请求未能完成，请稍后重试。');
        }
        return fallback || '请求未能完成，请稍后重试。';
    }

    function el(tag, className, text) {
        var node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = text;
        return node;
    }

    function clearNode(node) {
        while (node && node.firstChild) node.removeChild(node.firstChild);
    }

    function formatSavedAt(iso) {
        if (!iso) return '';
        var date = new Date(iso);
        if (isNaN(date.getTime())) return iso; /* 非法值原样显示，不编造 */
        var pad = function (n) { return (n < 10 ? '0' : '') + n; };
        return date.getFullYear() + '-' + pad(date.getMonth() + 1) + '-'
            + pad(date.getDate()) + ' ' + pad(date.getHours()) + ':'
            + pad(date.getMinutes());
    }

    function requestPlans(cursor) {
        var path = '/plans?limit=' + PAGE_SIZE
            + (cursor ? '&cursor=' + encodeURIComponent(cursor) : '');
        return fetch(API_BASE + path, { credentials: 'include' })
            .then(function (response) {
                if (response.status === 200) return response.json();
                var error = new Error('我的规划暂时无法读取，请稍后重试。');
                error.status = response.status;
                throw error;
            });
    }

    function requestPlanVersions(planId, cursor) {
        var path = '/plans/' + encodeURIComponent(planId) + '/reports?limit=50'
            + (cursor ? '&cursor=' + encodeURIComponent(cursor) : '');
        return fetch(API_BASE + path, { credentials: 'include' })
            .then(function (response) {
                if (response.status === 200) return response.json();
                var error = new Error('历史版本暂时无法读取，请稍后重试。');
                error.status = response.status;
                throw error;
            });
    }

    function reportUrl(artifactId) {
        return API_BASE + '/artifacts/' + encodeURIComponent(artifactId)
            + '/content';
    }

    var VERSION_ASSESSMENT = {
        complete: '内容已保存',
        partial: '部分安排待补齐',
        needs_decision: '需要先确认',
    };

    /* 报告风格显示名：与后端 ReportGoal.style 的公开枚举对齐。style 与
       thread_id 都是历史接口的可选字段——旧数据/未知值一律显示「—」或
       整段省略，绝不猜测默认风格、不把旧版误标。 */
    var VERSION_STYLES = {
        'professional-handbook': '专业手册',
        'travel-magazine': '旅行杂志',
    };

    function versionStyleLabel(style) {
        return VERSION_STYLES[style] || '';
    }

    /* 来源会话只展示短标识：长 id 截前 8 位加省略号，短 id 原样。 */
    function shortThreadId(threadId) {
        var value = String(threadId || '').trim();
        if (!value) return '';
        return value.length <= 12 ? value : value.slice(0, 8) + '…';
    }

    function versionAssessmentLabel(version) {
        if (version && version.assessment_label) return version.assessment_label;
        return VERSION_ASSESSMENT[version && version.assessment] || '';
    }

    function versionTitle(plan, version) {
        var name = version.title || plan.title || plan.origin_name || '行程报告';
        return name;
    }

    function openVersionReport(plan, version) {
        var url = version.content_url || reportUrl(version.artifact_id);
        var title = versionTitle(plan, version);
        var panel = window.WorkbenchReportPanel;
        if (panel && panel.open(url, title)) return;
        window.open(url, '_blank', 'noopener');
    }

    function renderVersionItem(plan, version) {
        var item = el('li', 'ph-reports-version');
        if (version.is_latest) item.classList.add('is-latest');
        var info = el('div', 'ph-reports-version-info');
        var label = version.report_version !== null && version.report_version !== undefined
            ? '第 ' + version.report_version + ' 版'
            : '早期版本';
        var tags = [label];
        if (version.is_latest) tags.push('当前');
        if (version.legacy_unassessed) tags.push('未评估');
        else if (versionAssessmentLabel(version)) tags.push(versionAssessmentLabel(version));
        if (version.report_outdated) tags.push('基于旧版本');
        info.appendChild(el('p', 'ph-reports-version-title', tags.join(' · ')));
        var metaParts = [formatSavedAt(version.created_at) + ' 保存'];
        // 风格：接口未提供或未知值显示「—」，不猜测默认风格。
        metaParts.push('风格：' + (versionStyleLabel(version.style) || '—'));
        var thread = shortThreadId(version.thread_id);
        // 来源会话：旧版本可能没有该字段，整段省略而非显示空洞的「—」。
        if (thread) metaParts.push('来源会话 #' + thread);
        info.appendChild(el('p', 'ph-reports-version-meta',
            metaParts.join(' · ')));
        item.appendChild(info);
        var actions = el('div', 'ph-reports-version-actions');
        var view = el('button', 'ph-reports-version-view', '查看');
        view.type = 'button';
        view.addEventListener('click', function () { openVersionReport(plan, version); });
        actions.appendChild(view);
        var download = el('a', 'ph-reports-download', '下载');
        download.href = (version.content_url || reportUrl(version.artifact_id)) + '?download=1';
        download.setAttribute('download', '');
        if (window.HeritageReportDownload) window.HeritageReportDownload.bindLink(download);
        actions.appendChild(download);
        item.appendChild(actions);
        return item;
    }

    function renderReportPreview(plan) {
        var frame = el('div', 'ph-reports-preview');
        var iframe = document.createElement('iframe');
        iframe.className = 'ph-reports-frame';
        iframe.setAttribute('sandbox', FRAME_SANDBOX);
        var artifactId = plan.artifact_id || (plan.artifact && plan.artifact.artifact_id);
        iframe.src = plan.content_url || reportUrl(artifactId);
        iframe.title = '行程报告预览';
        iframe.loading = 'lazy';
        frame.appendChild(iframe);
        frame._disposeDownload = window.HeritageReportDownload
            ? window.HeritageReportDownload.bind(iframe, iframe.src.replace(window.location.origin, ''), plan.origin_name)
            : null;
        return frame;
    }

    function initPanel(root) {
        if (root.dataset.phReportsReady === '1') return null;
        root.dataset.phReportsReady = '1';
        var listNode = root.querySelector('[data-ph-reports="list"]');
        var moreNode = root.querySelector('[data-ph-reports="more"]');
        if (!listNode) return null;

        var state = { cursor: null, openRow: null, openToggle: null };

        /* 版块内一次只展开一份报告预览。 */
        function closeOpenPreview() {
            if (!state.openRow) return;
            var preview = state.openRow.querySelector('.ph-reports-preview');
            if (preview) {
                if (preview._disposeDownload) preview._disposeDownload();
                preview.parentNode.removeChild(preview);
            }
            if (state.openToggle) state.openToggle.textContent = '查看攻略';
            state.openRow = null;
            state.openToggle = null;
        }
        var api = { closeOpenPreview: closeOpenPreview };

        function renderRow(plan) {
            var row = el('li', 'ph-reports-item');
            var artifactId = plan.artifact_id || (plan.artifact && plan.artifact.artifact_id);
            /* /plans 会包含只有工作稿、尚未生成报告的规划：此时没有任何
               Artifact 入口，绝不渲染指向 /artifacts/undefined 的无效链接。 */
            var hasReport = !!(artifactId || plan.content_url);
            var head = el('div', 'ph-reports-item-head');
            head.appendChild(el('p', 'ph-reports-item-title',
                plan.summary_available
                    ? (plan.title || (plan.origin_name ? plan.origin_name + '出发' : '非遗旅行')
                        + (plan.day_count ? ' · ' + plan.day_count + '日行程' : ''))
                    : (hasReport ? '行程摘要暂不可用' : '尚未生成攻略')));
            var actions = el('div', 'ph-reports-actions');
            if (hasReport) {
                var toggle = el('button',
                    'ph-plan-button is-secondary ph-reports-toggle',
                    '查看攻略');
                toggle.type = 'button';
                toggle.addEventListener('click', function () {
                    var url = plan.content_url || reportUrl(artifactId);
                    var title = plan.origin_name || plan.title || '行程报告';
                    /* 宿主提供右侧整幅面板（工作台，）时优先用它：
                       292px 侧栏里的就地预览读不了正文。 */
                    var panel = window.WorkbenchReportPanel;
                    if (panel && panel.open(url, title)) return;
                    /* 无面板的宿主回退为就地预览（模块保持独立可用）。 */
                    if (state.openRow === row) {
                        closeOpenPreview();
                        return;
                    }
                    closeOpenPreview();
                    row.appendChild(renderReportPreview(plan));
                    state.openRow = row;
                    state.openToggle = toggle;
                    toggle.textContent = '收起攻略';
                });
                actions.appendChild(toggle);
                if (plan.plan_id) {
                    var historyButton = el('button',
                        'ph-plan-button is-secondary ph-reports-history-toggle',
                        '历史版本');
                    historyButton.type = 'button';
                    var historyBox = null;
                    historyButton.addEventListener('click', function () {
                        if (historyBox && historyBox.isConnected) {
                            historyBox.remove();
                            historyBox = null;
                            historyButton.textContent = '历史版本';
                            return;
                        }
                        historyBox = el('div', 'ph-reports-versions');
                        historyBox.appendChild(el('p', 'ph-reports-versions-empty',
                            '正在读取历史版本…'));
                        row.appendChild(historyBox);
                        historyButton.textContent = '收起版本';
                        var versionCursor = null;
                        var versionList = null;
                        var versionMore = null;
                        function loadVersions(append) {
                            requestPlanVersions(plan.plan_id, append ? versionCursor : null)
                                .then(function (body) {
                                if (!historyBox || !historyBox.isConnected) return;
                                var versions = body.reports || [];
                                if (!append) {
                                    clearNode(historyBox);
                                    versionList = el('ul', 'ph-reports-version-list');
                                    historyBox.appendChild(versionList);
                                    if (!versions.length) {
                                        historyBox.appendChild(el('p', 'ph-reports-versions-empty',
                                            '还没有可回看的历史版本。'));
                                    }
                                }
                                versions.forEach(function (version) {
                                    versionList.appendChild(renderVersionItem(plan, version));
                                });
                                versionCursor = body.next_cursor || null;
                                if (versionMore) { versionMore.remove(); versionMore = null; }
                                if (versionCursor) {
                                    versionMore = el('button',
                                        'ph-plan-button is-secondary ph-reports-versions-more',
                                        '加载更早版本');
                                    versionMore.type = 'button';
                                    versionMore.addEventListener('click', function () {
                                        loadVersions(true);
                                    });
                                    historyBox.appendChild(versionMore);
                                }
                            }).catch(function (error) {
                                if (!historyBox || !historyBox.isConnected) return;
                                var message = error && error.status === 401
                                    ? '请先登录后再查看历史版本。'
                                    : userErrorText(error, '历史版本暂时无法读取，请稍后重试。');
                                if (append && versionList) {
                                    historyBox.appendChild(el('p', 'ph-reports-versions-empty', message));
                                } else {
                                    clearNode(historyBox);
                                    historyBox.appendChild(el('p', 'ph-reports-versions-empty', message));
                                }
                            });
                        }
                        loadVersions(false);
                    });
                    actions.appendChild(historyButton);
                }
            } else {
                actions.appendChild(el('span', 'ph-reports-item-empty', '尚未生成攻略'));
            }
            head.appendChild(actions);
            row.appendChild(head);

            var metaParts = [];
            if (plan.summary_available) {
                if (plan.day_count !== null && plan.day_count !== undefined) {
                    metaParts.push(plan.day_count + ' 天');
                }
                if (plan.stop_count !== null && plan.stop_count !== undefined) {
                    metaParts.push(plan.stop_count + ' 项安排');
                }
                if (plan.pending_count) {
                    metaParts.push(plan.pending_count + ' 项待确认');
                }
                if (plan.route_unmeasured_count) {
                    metaParts.push(plan.route_unmeasured_count + ' 段交通未测量');
                }
                if (plan.verification_count) {
                    metaParts.push(plan.verification_count + ' 项信息待核实');
                }
            }
            // 报告风格是 /plans 的可选字段：已保存报告且值已知才显示，
            // 未知/旧数据不显示占位，避免整列「—」噪音。
            var styleLabel = hasReport ? versionStyleLabel(plan.style) : '';
            if (styleLabel) metaParts.push('风格：' + styleLabel);
            row.appendChild(el('p', 'ph-reports-item-meta',
                metaParts.join(' · ')));
            if (plan.summary_available && plan.heritage_names
                    && plan.heritage_names.length) {
                var itinerary = el('details', 'ph-reports-summary');
                itinerary.appendChild(el('summary', null, '查看行程摘要'));
                var names = el('ul', 'ph-reports-item-heritages');
                Array.from(new Set(plan.heritage_names)).forEach(function (name) {
                    names.appendChild(el('li', null, name));
                });
                itinerary.appendChild(names);
                row.appendChild(itinerary);
            }
            var foot = el('div', 'ph-reports-item-foot');
            foot.appendChild(el('time', 'ph-reports-saved-at', formatSavedAt(plan.created_at || plan.saved_at) + ' 保存'));
            var thread = shortThreadId(plan.thread_id);
            if (thread) {
                foot.appendChild(el('span', 'ph-reports-thread', '来源会话 #' + thread));
            }
            if (hasReport) {
                var download = el('a', 'ph-reports-download', '下载 HTML');
                download.href = (plan.content_url || reportUrl(artifactId)) + '?download=1';
                download.setAttribute('download', '');
                if (window.HeritageReportDownload) window.HeritageReportDownload.bindLink(download);
                foot.appendChild(download);
            }
            row.appendChild(foot);
            return row;
        }

        function load(cursor, append) {
            if (!append) {
                state.cursor = null;
                closeOpenPreview();
                clearNode(listNode);
                listNode.appendChild(el('p', 'ph-reports-empty', '正在加载…'));
            }
            return requestPlans(cursor).then(function (body) {
                state.cursor = body.next_cursor || null;
                var plans = body.reports || [];
                if (!append) clearNode(listNode);
                if (!plans.length && !append) {
                    listNode.appendChild(el('p', 'ph-reports-empty',
                        '还没有已保存的攻略；生成攻略并保存后会显示在这里。'));
                }
                plans.forEach(function (plan) {
                    listNode.appendChild(renderRow(plan));
                });
                if (moreNode) moreNode.hidden = !state.cursor;
            }).catch(function (error) {
                if (!append) clearNode(listNode);
                listNode.appendChild(el('p', 'ph-reports-error',
                    error.status === 401
                        ? '请先登录后再查看我的规划。'
                        : userErrorText(error, '加载失败，请稍后重试。')));
                if (moreNode) moreNode.hidden = true;
            });
        }

        if (moreNode) {
            var moreButton = el('button',
                'ph-plan-button is-secondary ph-reports-more', '加载更多');
            moreButton.type = 'button';
            moreButton.addEventListener('click', function () {
                if (state.cursor) load(state.cursor, true);
            });
            moreNode.appendChild(moreButton);
            moreNode.hidden = true;
        }
        load(null, false);

        return {
            refresh: function () { load(null, false); },
        };
    }

    var _panels = [];

    function initAll(roots) {
        Array.prototype.slice.call(roots || []).forEach(function (root) {
            var panel = initPanel(root); /* 已绑定的面板返回 null */
            if (panel && _panels.indexOf(panel) === -1) _panels.push(panel);
        });
        return _panels.slice();
    }

    document.addEventListener('DOMContentLoaded', function () {
        initAll(document.querySelectorAll('[data-ph-reports-panel="1"]'));
    });

    window.PlanningReports = {
        init: initAll,
        refresh: function () {
            _panels.forEach(function (panel) { panel.refresh(); });
        },
    };
})();
