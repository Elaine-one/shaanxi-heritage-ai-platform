// 创作者中心：统一列表、真实指标与作品编辑。接口由现有创作 API 提供。
class CreationCenter {
    constructor() {
        this.currentUser = null;
        this.currentTab = 'my-creations';
        this.collections = {};
        this.errors = {};
        this.requests = {};
        this.filters = {};
        this.pageSize = 8;
        this.ready = this.init();
    }

    async init() {
        this.bindEvents();
        try {
            this.currentUser = await window.checkBackendAuth(true);
            if (!this.currentUser) {
                this.showSignedOut();
                return;
            }
            await this.loadProfile();
            const requestedTab = new URLSearchParams(window.location.search).get('tab');
            await this.switchTab(this.tabInfo()[requestedTab] ? requestedTab : 'my-creations');
            if (this.currentTab !== 'my-creations') await this.loadCollection('my-creations');
        } catch (error) {
            this.showState('暂时无法连接创作者中心', error.message, 'retry');
        }
    }

    tabInfo() {
        return {
            'my-creations': ['作品管理', '管理你的非遗作品，让创作持续发生。', '/api/creations/my_creations/'],
            'view-history': ['浏览历史', '重温看过的作品，继续发现非遗之美。', '/api/creation-history/'],
            favorites: ['我的收藏', '保存喜爱的作品，留住每一次灵感。', '/api/creation-favorites/'],
            liked: ['我的点赞', '那些让你心动的创作，都在这里。', '/api/creation-likes/'],
            analytics: ['数据概览', '了解作品积累的关注与互动。'],
            settings: ['账户与数据', '管理个人资料与作品数据。']
        };
    }

    bindEvents() {
        document.querySelectorAll('[data-tab]').forEach(button => button.addEventListener('click', () => this.switchTab(button.dataset.tab)));
        document.querySelectorAll('[data-action="create"]').forEach(button => button.addEventListener('click', () => this.openEditor()));
        document.querySelectorAll('[data-close]').forEach(button => button.addEventListener('click', () => document.getElementById(button.dataset.close).close()));
        document.querySelectorAll('dialog').forEach(dialog => {
            dialog.addEventListener('cancel', event => { if (dialog.id === 'workEditor' && this.saving) event.preventDefault(); });
            dialog.addEventListener('click', event => { if (event.target === dialog && event.clientX !== 0) {
                if (dialog.id === 'workEditor' && this.saving) return;
                const bounds = dialog.getBoundingClientRect();
                if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom) dialog.close();
            } });
        });
        document.querySelectorAll('[data-status]').forEach(button => button.addEventListener('click', () => {
            this.getFilters().status = button.dataset.status;
            this.getFilters().page = 1;
            this.renderList();
        }));
        for (const [id, key, event] of [['workSearch','search','input'],['typeFilter','type','change'],['sortOrder','sort','change']]) {
            document.getElementById(id).addEventListener(event, e => {
                this.getFilters()[key] = e.target.value;
                this.getFilters().page = 1;
                this.renderList();
            });
        }
        document.getElementById('previousPage').onclick = () => this.changePage(-1);
        document.getElementById('nextPage').onclick = () => this.changePage(1);
        document.getElementById('refreshBtn').onclick = () => this.refreshAllData();
        document.getElementById('clearHistoryBtn').onclick = () => this.clearViewHistory();
        document.getElementById('exportDataBtn').onclick = () => this.exportData();
        document.getElementById('analyticsRange').onchange = () => this.renderAnalytics();
        document.getElementById('editorForm').onsubmit = event => { event.preventDefault(); this.saveWork(event.submitter); };
        document.getElementById('editType').onchange = () => this.updateFileHint();
        document.getElementById('workList').onclick = event => {
            const button = event.target.closest('[data-action]');
            if (!button) return;
            const { action, id } = button.dataset;
            if (action === 'retry') this.loadCollection(this.currentTab, true);
            if (action === 'reset') this.resetFilters();
            if (action === 'create') this.openEditor();
            if (action === 'edit') this.openEditor(id);
            if (action === 'view') this.viewCreation(id);
            if (action === 'comments') this.viewComments(id);
            if (action === 'delete') this.deleteCreation(id);
            if (action === 'unfavorite') this.unfavorite(id);
        };
    }

    async loadProfile() {
        const name = this.currentUser.profile?.display_name || this.currentUser.display_name || this.currentUser.username || '创作者';
        document.getElementById('userDisplayName').textContent = name;
        let profile = this.currentUser;
        try { profile = await window.API.userProfile.getUserProfile(); } catch (_) { /* 账户接口仍可提供基本资料 */ }
        const avatar = document.getElementById('userAvatar');
        avatar.src = this.mediaUrl(profile?.avatar || profile?.profile?.avatar || this.currentUser.profile?.avatar) || '../static/common/default-avatar.png';
        avatar.onerror = () => { avatar.onerror = null; avatar.src = '../static/common/default-avatar.png'; };
    }

    showSignedOut() {
        document.querySelector('.metrics').hidden = true;
        document.getElementById('statusFilter').hidden = true;
        document.querySelector('.list-toolbar').hidden = true;
        this.showState('登录后管理你的作品', '作品、收藏与创作数据会在登录后显示。');
        document.getElementById('workList').innerHTML += '<div class="login-action"><a class="primary" href="login.html?redirect=%2Fpages%2Fcreation-center.html">前往登录</a></div>';
        document.getElementById('refreshBtn').disabled = true;
        document.querySelectorAll('.studio-sidebar button:not([data-action="create"])').forEach(button => button.disabled = true);
    }

    redirectToLogin() {
        const redirect = encodeURIComponent(window.location.pathname + window.location.search);
        window.location.href = `login.html?redirect=${redirect}`;
    }

    getFilters() {
        return this.filters[this.currentTab] ||= { status: 'all', search: '', type: 'all', sort: 'latest', page: 1 };
    }

    async switchTab(tab) {
        const info = this.tabInfo()[tab];
        if (!info) return;
        if (this.currentTab !== tab) window.scrollTo({ top: 0, behavior: 'instant' });
        this.currentTab = tab;
        document.querySelectorAll('[data-tab]').forEach(button => {
            const active = button.dataset.tab === tab;
            button.classList.toggle('active', active);
            if (active) button.setAttribute('aria-current', 'page'); else button.removeAttribute('aria-current');
        });
        document.getElementById('pageTitle').textContent = info[0];
        document.getElementById('pageDescription').textContent = info[1];
        const isList = Boolean(info[2]);
        document.getElementById('listPanel').hidden = !isList;
        document.getElementById('analyticsPanel').hidden = tab !== 'analytics';
        document.getElementById('settingsPanel').hidden = tab !== 'settings';
        if (isList) {
            const filters = this.getFilters();
            document.getElementById('workSearch').value = filters.search;
            document.getElementById('typeFilter').value = filters.type;
            document.getElementById('sortOrder').value = filters.sort;
            window.UnifiedSelect?.refresh();
            document.getElementById('statusFilter').hidden = tab !== 'my-creations';
            document.getElementById('clearHistoryBtn').hidden = tab !== 'view-history';
            document.getElementById('listHeading').textContent = tab === 'my-creations' ? '全部作品' : info[0];
            if (this.collections[tab]) this.renderList();
            else await this.loadCollection(tab);
        } else if (tab === 'analytics') {
            if (!this.collections['my-creations']) await this.loadCollection('my-creations');
            this.renderAnalytics();
        }
    }

    async request(url, options = {}) {
        const config = { credentials: 'same-origin', ...options, headers: { ...options.headers } };
        if (options.method && options.method !== 'GET') {
            const tokenResponse = await fetch('/api/auth/csrf/', { credentials: 'same-origin' });
            if (!tokenResponse.ok) throw new Error('无法获取安全令牌，请刷新后重试');
            const token = await tokenResponse.json();
            config.headers['X-CSRFToken'] = token.csrfToken || token.csrf_token || '';
            if (!config.headers['X-CSRFToken']) throw new Error('无法获取安全令牌，请刷新后重试');
        }
        const response = await fetch(url, config);
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            const message = data.detail || data.error || Object.values(data).flat().filter(value => typeof value === 'string').join('；');
            const error = new Error(typeof message === 'string' && message ? message : '请求失败，请稍后重试');
            error.status = response.status;
            throw error;
        }
        if (response.status === 204) return null;
        return response.json();
    }

    async fetchAll(url) {
        const rows = [], seen = new Set();
        let next = url;
        while (next) {
            const parsed = new URL(next, window.location.origin);
            if (parsed.origin !== window.location.origin || !parsed.pathname.startsWith('/api/') || seen.has(parsed.href)) throw new Error('分页数据异常，请重新加载');
            seen.add(parsed.href);
            const data = await this.request(parsed.pathname + parsed.search);
            if (Array.isArray(data)) { rows.push(...data); break; }
            if (!Array.isArray(data.results)) throw new Error('数据格式异常，请重新加载');
            rows.push(...data.results);
            next = data.next;
        }
        return rows;
    }

    async loadCollection(tab, force = false) {
        if (this.pending?.[tab] && !force) return this.pending[tab];
        this.pending ||= {};
        const requestId = this.requests[tab] = (this.requests[tab] || 0) + 1;
        if (this.currentTab === tab) this.showState('正在加载…', '', null, true);
        const operation = (async () => {
            try {
                const rows = await this.fetchAll(this.tabInfo()[tab][2]);
                if (this.requests[tab] !== requestId) return;
                this.collections[tab] = rows;
                delete this.errors[tab];
                if (tab === 'my-creations') this.updateMetrics();
                if (this.currentTab === tab) this.renderList();
                if (tab === 'my-creations' && this.currentTab === 'analytics') this.renderAnalytics();
            } catch (error) {
                if (this.requests[tab] !== requestId) return;
                this.errors[tab] = error.message;
                if (this.currentTab === tab) this.showState('暂时没有加载出来', error.message, 'retry');
                if (tab === 'my-creations' && this.currentTab === 'analytics') this.renderAnalytics();
            } finally {
                if (this.requests[tab] === requestId) delete this.pending[tab];
            }
        })();
        this.pending[tab] = operation;
        return operation;
    }

    normalizeRecord(item, tab = this.currentTab) {
        if (item && Object.prototype.hasOwnProperty.call(item, 'creation') && (!item.creation || typeof item.creation !== 'object')) return null;
        const wrapped = item?.creation && typeof item.creation === 'object';
        const work = wrapped ? item.creation : item;
        if (!work || !/^\d+$/.test(String(work.id))) return null;
        return { work, recordId: item.id, time: tab === 'view-history' ? item.viewed_at : tab === 'my-creations' ? work.updated_at || work.created_at : item.created_at || work.updated_at };
    }

    filteredRecords() {
        const filters = this.getFilters(), query = filters.search.trim().toLocaleLowerCase();
        const records = (this.collections[this.currentTab] || []).map(item => this.normalizeRecord(item)).filter(Boolean).filter(({work}) => {
            return (this.currentTab !== 'my-creations' || filters.status === 'all' || work.status === filters.status) &&
                (filters.type === 'all' || work.type === filters.type) &&
                (!query || (String(work.title || '') + ' ' + String(work.description || '')).toLocaleLowerCase().includes(query));
        });
        return records.sort((a, b) => filters.sort === 'views' ? this.number(b.work.view_count) - this.number(a.work.view_count) : filters.sort === 'likes' ? this.number(b.work.like_count) - this.number(a.work.like_count) : (Date.parse(b.time) || 0) - (Date.parse(a.time) || 0));
    }

    renderList() {
        const tab = this.currentTab;
        if (!this.tabInfo()[tab]?.[2]) return;
        if (this.errors[tab]) { this.showState('暂时没有加载出来', this.errors[tab], 'retry'); return; }
        const filters = this.getFilters(), records = this.filteredRecords(), total = records.length;
        document.querySelectorAll('[data-status]').forEach(button => { const active = button.dataset.status === filters.status; button.classList.toggle('active', active); button.setAttribute('aria-pressed', String(active)); });
        document.getElementById('listCount').textContent = total + ' 件作品';
        document.getElementById('clearHistoryBtn').disabled = !(this.collections['view-history'] || []).length;
        filters.page = Math.max(1, Math.min(filters.page, Math.ceil(total / this.pageSize) || 1));
        if (!total) {
            const filtered = filters.status !== 'all' || filters.search || filters.type !== 'all';
            const titles = { 'my-creations':'还没有作品，开始第一次创作吧', 'view-history':'还没有浏览记录', favorites:'还没有收藏的作品', liked:'还没有点赞的作品' };
            this.showState(filtered ? '没有符合条件的作品' : titles[tab], filtered ? '调整关键词、类型或状态再试试。' : '每一次记录，都是非遗传承的一部分。', filtered ? 'reset' : tab === 'my-creations' ? 'create' : 'discover');
            return;
        }
        const start = (filters.page - 1) * this.pageSize;
        document.getElementById('workList').innerHTML = records.slice(start, start + this.pageSize).map(record => this.renderRow(record)).join('');
        document.getElementById('workList').setAttribute('aria-busy', 'false');
        document.getElementById('listFooter').hidden = false;
        document.getElementById('pageInfo').textContent = '显示 ' + (start + 1) + '–' + Math.min(start + this.pageSize, total) + ' / ' + total + ' 件';
        document.getElementById('pageNumber').textContent = filters.page + ' / ' + Math.ceil(total / this.pageSize);
        document.getElementById('previousPage').disabled = filters.page <= 1;
        document.getElementById('nextPage').disabled = start + this.pageSize >= total;
    }

    renderRow({work, recordId, time}) {
        const own = this.currentTab === 'my-creations', id = Number(work.id);
        const status = this.statusLabel(work.status);
        const author = work.user?.display_name || work.user?.profile?.display_name || work.user?.username || work.author?.display_name || work.author?.username || '创作者';
        const dates = { 'my-creations':'更新于', 'view-history':'浏览于', favorites:'收藏于', liked:'点赞于' };
        const actions = own ? '<button data-action="edit" data-id="' + id + '">编辑</button><button data-action="comments" data-id="' + id + '">评论</button><button class="text-danger" data-action="delete" data-id="' + id + '">删除</button>' : '<button data-action="view" data-id="' + id + '">查看作品</button>' + (this.currentTab === 'favorites' ? '<button data-action="unfavorite" data-id="' + Number(recordId) + '">取消收藏</button>' : '');
        return '<article class="work-row" data-id="' + id + '"><button class="work-cover" data-action="view" data-id="' + id + '" aria-label="查看作品：' + this.escape(work.title) + '">' + this.renderMedia(work) + '<span class="type-badge">' + this.typeLabel(work.type) + '</span></button><div class="work-details"><button class="work-title" data-action="view" data-id="' + id + '">' + this.escape(work.title || '未命名作品') + '</button><p class="work-description">' + this.escape(work.description || '暂无说明') + '</p><div class="work-meta">' + (own ? '<span class="status ' + this.safeStatus(work.status) + '">' + status + '</span><span>' + (work.is_public === false ? '仅自己可见' : '公开') + '</span>' : '<span>' + this.escape(author) + '</span>') + '<span>' + dates[this.currentTab] + ' ' + this.formatDate(time) + '</span></div></div><div class="work-side"><div class="work-numbers"><span><strong>' + this.number(work.view_count) + '</strong>浏览</span><span><strong>' + this.number(work.like_count) + '</strong>点赞</span><span><strong>' + this.number(work.comment_count) + '</strong>评论</span></div><div class="row-actions">' + actions + '</div></div></article>';
    }

    renderMedia(work) {
        const image = this.mediaUrl(work.thumbnail || work.image_url || (work.type === 'photo' ? work.media_file || work.url : ''));
        if (image) return '<img src="' + this.escape(image) + '" alt="" loading="lazy">';
        const video = work.type === 'video' && this.mediaUrl(work.video_url || work.media_file || work.url);
        if (video) return '<video src="' + this.escape(video) + '#t=0.1" preload="metadata" muted playsinline tabindex="-1" aria-hidden="true"></video>';
        return '<i class="fas ' + ({video:'fa-video', photo:'fa-image', article:'fa-file-lines', music:'fa-music'}[work.type] || 'fa-file') + ' cover-placeholder" aria-hidden="true"></i>';
    }

    showState(title, description = '', action, busy = false) {
        const buttons = { retry:['重试','retry'], reset:['清除筛选','reset'], create:['发布第一件作品','create'] };
        const item = buttons[action];
        document.getElementById('workList').innerHTML = '<div class="list-state" role="' + (busy ? 'status' : 'region') + '"><i class="' + (busy ? 'fas fa-circle-notch fa-spin' : 'far fa-folder-open') + '" aria-hidden="true"></i><h3>' + this.escape(title) + '</h3><p>' + this.escape(description) + '</p>' + (item ? '<button class="quiet-button" data-action="' + item[1] + '">' + item[0] + '</button>' : action === 'discover' ? '<a class="quiet-button" href="user-creation.html">去发现作品</a>' : '') + '</div>';
        document.getElementById('workList').setAttribute('aria-busy', String(busy));
        document.getElementById('listFooter').hidden = true;
    }

    resetFilters() {
        delete this.filters[this.currentTab];
        this.switchTab(this.currentTab);
    }

    changePage(delta) {
        this.getFilters().page += delta;
        this.renderList();
        document.getElementById('listPanel').scrollIntoView({ block:'start', behavior:'auto' });
    }

    updateMetrics() {
        const works = this.collections['my-creations'] || [];
        for (const [id, value] of [['totalCreations', works.length], ['totalViews', this.sum(works,'view_count')], ['totalLikes',this.sum(works,'like_count')], ['totalComments',this.sum(works,'comment_count')]]) document.getElementById(id).textContent = value.toLocaleString('zh-CN');
    }

    analyticsWorks(range, now = new Date()) {
        const works = this.collections['my-creations'] || [];
        if (range === 'all') return works;
        const since = new Date(now); since.setHours(0,0,0,0); since.setDate(since.getDate() - Number(range) + 1);
        return works.filter(work => Date.parse(work.created_at) >= since.getTime() && Date.parse(work.created_at) <= now.getTime());
    }

    renderAnalytics() {
        const container = document.getElementById('analyticsContent');
        if (this.errors['my-creations']) { container.innerHTML = '<p class="list-state">作品数据暂时不可用，请点击右上角刷新数据。</p>'; return; }
        const range = document.getElementById('analyticsRange').value;
        const works = this.analyticsWorks(range), types = ['video','photo','article','music'];
        document.getElementById('analyticsScope').textContent = '按作品创建时间筛选。浏览、点赞和评论为这些作品的累计指标，不代表期间新增量。';
        const top = [...works].sort((a,b) => this.number(b.view_count) - this.number(a.view_count)).slice(0,5);
        container.innerHTML = '<div class="analytics-summary"><div><strong>' + works.length + '</strong>范围内作品</div><div><strong>' + this.sum(works,'view_count') + '</strong>作品累计浏览</div><div><strong>' + this.sum(works,'like_count') + '</strong>作品累计获赞</div></div><div class="analytics-grid"><div class="analytics-card"><h3>作品类型分布</h3>' + types.map(type => {
            const count = works.filter(work => work.type === type).length;
            return '<div class="type-row"><span>' + this.typeLabel(type) + '</span><div class="type-track"><span style="width:' + (works.length ? count / works.length * 100 : 0) + '%"></span></div><span>' + count + '</span></div>';
        }).join('') + '</div><div class="analytics-card"><h3>浏览最多的作品</h3>' + (top.length ? top.map((work,index) => '<div class="ranking-row"><span>' + (index+1) + '. ' + this.escape(work.title) + '</span><span>' + this.number(work.view_count) + ' 浏览</span></div>').join('') : '<p class="muted">这个时间范围内还没有作品。</p>') + '</div></div>';
    }

    openEditor(id) {
        if (!this.currentUser) {
            this.redirectToLogin();
            return;
        }
        if (this.saving) return;
        const work = id ? (this.collections['my-creations'] || []).find(work => String(work.id) === String(id)) : null;
        if (id && !work) return;
        this.editingId = work?.id || null;
        this.editingWork = work;
        document.getElementById('editorForm').reset();
        document.getElementById('editorHeading').textContent = work ? '编辑作品' : '发布作品';
        document.getElementById('editTitle').value = work?.title || '';
        this.loadProjectChoices(work);
        document.getElementById('editDescription').value = work?.description || '';
        document.getElementById('editType').value = work?.type || 'video';
        document.getElementById('editType').disabled = Boolean(work);
        document.getElementById('editVisibility').value = work?.is_public === false ? 'false' : 'true';
        document.getElementById('editTags').value = (work?.tags || []).map(tag => typeof tag === 'string' ? tag : tag.name || '').join('，');
        document.getElementById('editorError').textContent = '';
        document.getElementById('saveWorkBtn').textContent = work && work.status !== 'draft' ? '保存修改' : '发布作品';
        document.getElementById('saveDraftBtn').hidden = Boolean(work && work.status !== 'draft');
        this.updateFileHint();
        window.UnifiedSelect?.refresh();
        document.getElementById('workEditor').showModal();
    }

    async loadProjectChoices(work) {
        const select = document.getElementById('editHeritage');
        const version = this.projectRequest = (this.projectRequest || 0) + 1;
        select.disabled = true;
        select.replaceChildren(new Option('正在读取名录…', ''));
        try {
            const choices = await window.API.heritage.getProjectChoices();
            if (version !== this.projectRequest) return;
            select.replaceChildren(new Option('不关联项目', ''));
            for (const item of choices) {
                select.add(new Option([item.name, item.region].filter(Boolean).join(' · '), item.id));
            }
            if (work?.heritage_id && !choices.some(item => item.id === work.heritage_id)) {
                select.add(new Option('原关联已不可用（保留）', work.heritage_id));
            }
            select.value = work?.heritage_id || '';
            select.disabled = false;
        } catch {
            if (version !== this.projectRequest) return;
            select.replaceChildren(new Option('名录暂不可用，保留原关联', ''));
        }
        window.UnifiedSelect?.refresh();
    }

    updateFileHint() {
        const type = document.getElementById('editType').value, field = document.getElementById('editFile');
        field.accept = {video:'.mp4,.avi,.mov',photo:'.jpg,.jpeg,.png,.gif',music:'.mp3,.wav',article:''}[type];
        field.closest('label').hidden = type === 'article';
        document.getElementById('fileHint').textContent = this.editingId ? '不选择文件将保留原媒体；替换文件最大 50 MB。' : '上传' + this.typeLabel(type) + '文件，最大 50 MB。';
    }

    async saveWork(submitter) {
        if (this.saving) return;
        const title = document.getElementById('editTitle').value.trim(), description = document.getElementById('editDescription').value.trim();
        const type = document.getElementById('editType').value, file = document.getElementById('editFile').files[0];
        const error = document.getElementById('editorError');
        if (!title || !description) { error.textContent = '请填写作品标题与说明。'; return; }
        if (type !== 'article' && !file && !this.editingId) { error.textContent = '请上传对应的媒体文件。'; return; }
        const extensions = { video:['mp4','avi','mov'],photo:['jpg','jpeg','png','gif'],music:['mp3','wav'] };
        if (file && type !== 'article' && !extensions[type].includes(file.name.split('.').pop().toLowerCase())) { error.textContent = '文件格式与作品类型不匹配。'; return; }
        if (file?.size > 50 * 1024 * 1024) { error.textContent = '文件大小不能超过 50 MB。'; return; }
        const tags = [...new Set(document.getElementById('editTags').value.split(/[,，]/).map(tag => tag.trim()).filter(Boolean))];
        if (tags.length > 5) { error.textContent = '最多填写 5 个标签。'; return; }
        const payload = new FormData();
        const select = document.getElementById('editHeritage');
        if (select && !select.disabled && select.value !== String(this.editingWork?.heritage_id || '')) {
            payload.append('heritage_id', select.value);
        }
        for (const [key,value] of Object.entries({title,description,type,is_public:document.getElementById('editVisibility').value,tags:JSON.stringify(tags)})) payload.append(key,value);
        // 修改现有作品不改变审核状态；只有新作品或草稿的明确发布操作才设置状态。
        if (!this.editingId || this.editingWork.status === 'draft') payload.append('status', submitter?.value === 'draft' ? 'draft' : 'published');
        if (file && type !== 'article') payload.append('media_file',file);
        this.saving = true;
        const buttons = [...document.querySelectorAll('#editorForm button')]; buttons.forEach(button => button.disabled = true);
        error.textContent = '';
        try {
            await this.request(this.editingId ? '/api/creations/' + this.editingId + '/' : '/api/creations/', {method:this.editingId ? 'PATCH':'POST',body:payload});
            document.getElementById('workEditor').close();
            this.notify('作品已保存');
            await this.loadCollection('my-creations',true);
            if (this.currentTab !== 'my-creations') await this.switchTab('my-creations');
        } catch (failure) {
            if (failure && (failure.status === 401 || failure.status === 403)) {
                this.redirectToLogin();
                return;
            }
            error.textContent = failure.message;
        }
        finally { this.saving = false; buttons.forEach(button => button.disabled = false); }
    }

    viewCreation(id) { window.location.href = 'user-creation.html?creation=' + encodeURIComponent(id); }

    async confirm(title, message, label = '确认删除') {
        const dialog = document.getElementById('confirmDialog');
        document.getElementById('confirmHeading').textContent = title;
        document.getElementById('confirmMessage').textContent = message;
        document.getElementById('confirmAction').textContent = label;
        dialog.returnValue = '';
        document.getElementById('confirmAction').onclick = () => dialog.close('confirmed');
        return new Promise(resolve => {
            dialog.addEventListener('close', () => resolve(dialog.returnValue === 'confirmed'), {once:true});
            dialog.showModal();
            dialog.querySelector('[data-close]').focus();
        });
    }

    async deleteCreation(id) {
        const work = (this.collections['my-creations'] || []).find(work => String(work.id) === String(id));
        if (!work || !await this.confirm('删除作品', '“' + work.title + '”将被永久删除，无法恢复。')) return;
        try {
            await this.request('/api/creations/' + encodeURIComponent(id) + '/',{method:'DELETE'});
            this.collections['my-creations'] = this.collections['my-creations'].filter(work => String(work.id) !== String(id));
            // 其他列表可能包含同一作品，下次访问时重新读取。
            for (const tab of ['view-history','favorites','liked']) delete this.collections[tab];
            this.updateMetrics(); this.renderList(); this.notify('作品已删除');
        } catch (error) { this.notify(error.message,'error'); }
    }

    async viewComments(id) {
        const dialog = document.getElementById('commentsDialog');
        const generation = this.commentsRequest = (this.commentsRequest || 0) + 1;
        const work = (this.collections['my-creations'] || []).find(work => String(work.id) === String(id));
        document.getElementById('commentWorkTitle').textContent = work?.title || '作品评论';
        document.getElementById('commentsList').innerHTML = '<p class="list-state">正在加载评论…</p>';
        if (!dialog.open) dialog.showModal();
        try {
            const comments = await this.fetchAll('/api/creation-comments/?creation_id=' + encodeURIComponent(id));
            if (!dialog.open || this.commentsRequest !== generation) return;
            document.getElementById('commentsList').innerHTML = comments.length ? comments.map(comment => '<article class="comment-row"><div class="comment-meta"><strong>' + this.escape(comment.user?.display_name || comment.user?.username || '用户') + '</strong><span>' + this.formatDate(comment.created_at) + '</span><button class="text-danger" data-comment-id="' + Number(comment.id) + '">删除</button></div><p>' + this.escape(comment.content) + '</p></article>').join('') : '<p class="list-state">这件作品还没有评论。</p>';
            document.querySelectorAll('[data-comment-id]').forEach(button => button.onclick = () => this.deleteComment(button.dataset.commentId,id));
        } catch (error) {
            if (dialog.open && this.commentsRequest === generation) {
                const container = document.getElementById('commentsList');
                container.innerHTML = '<p class="form-error">' + this.escape(error.message) + '</p><button class="quiet-button" id="retryComments">重新加载</button>';
                container.querySelector('button').onclick = () => this.viewComments(id);
            }
        }
    }

    async deleteComment(id, workId) {
        if (!await this.confirm('删除评论','删除后这条评论将不再显示。')) return;
        try {
            await this.request('/api/creation-comments/' + encodeURIComponent(id) + '/',{method:'DELETE'});
            await this.viewComments(workId);
            await this.loadCollection('my-creations',true);
            this.notify('评论已删除');
        } catch (error) { this.notify(error.message,'error'); }
    }

    async clearViewHistory() {
        if (!await this.confirm('清空浏览历史','将清空全部作品浏览记录，无法恢复。','确认清空')) return;
        try {
            await this.request('/api/creation-history/clear/',{method:'DELETE'});
            this.collections['view-history'] = [];
            if (this.currentTab === 'view-history') this.renderList();
            this.notify('浏览历史已清空');
        } catch (error) { this.notify(error.message,'error'); }
    }

    async unfavorite(id) {
        try {
            await this.request('/api/creation-favorites/' + encodeURIComponent(id) + '/',{method:'DELETE'});
            this.collections.favorites = this.collections.favorites.filter(record => String(record.id) !== String(id));
            if (this.currentTab === 'favorites') this.renderList();
            this.notify('已取消收藏');
        } catch (error) { this.notify(error.message,'error'); }
    }

    async exportData() {
        if (!this.collections['my-creations'] || this.errors['my-creations']) await this.loadCollection('my-creations',true);
        if (this.errors['my-creations']) { this.notify('作品加载失败，暂时无法导出','error'); return; }
        const fields = ['id','title','description','type','status','is_public','tags','view_count','like_count','comment_count','created_at','updated_at'];
        const data = { exported_at:new Date().toISOString(), works:(this.collections['my-creations'] || []).map(work => Object.fromEntries(fields.map(key => [key,work[key]]))) };
        const url = URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:'application/json;charset=utf-8'}));
        const link = document.createElement('a');
        link.href = url; link.download = '非遗作品清单_' + new Date().toISOString().slice(0,10) + '.json';
        document.body.appendChild(link); link.click(); link.remove();
        setTimeout(() => URL.revokeObjectURL(url),1000);
        this.notify('作品清单已导出');
    }

    async refreshAllData() {
        const button = document.getElementById('refreshBtn');
        if (button.disabled) return;
        button.disabled = true;
        try {
            const tabs = this.tabInfo()[this.currentTab]?.[2] && this.currentTab !== 'my-creations' ? ['my-creations',this.currentTab] : ['my-creations'];
            await Promise.allSettled(tabs.map(tab => this.loadCollection(tab,true)));
            if (this.currentTab === 'analytics') this.renderAnalytics();
        } finally { button.disabled = false; }
    }

    notify(message, type = 'success') { if (typeof NotificationManager !== 'undefined') NotificationManager[type](message,{key:'creator-center-feedback'}); }
    escape(value) { return String(value ?? '').replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char])); }
    number(value) { const number = Number(value); return Number.isFinite(number) ? Math.max(0,number) : 0; }
    sum(works,key) { return works.reduce((sum,work) => sum + this.number(work[key]),0); }
    safeStatus(status) { return ['published','draft','reviewing','rejected','archived'].includes(status) ? status : 'unknown'; }
    statusLabel(status) { return {published:'已发布',draft:'草稿',reviewing:'审核中',rejected:'未通过',archived:'已归档'}[status] || '未知状态'; }
    typeLabel(type) { return {video:'视频',photo:'图片',article:'文章',music:'音乐'}[type] || '作品'; }
    formatDate(value) { const date = new Date(value); return Number.isNaN(date.getTime()) ? '—' : date.toLocaleDateString('zh-CN',{year:'numeric',month:'2-digit',day:'2-digit'}); }
    mediaUrl(value) {
        if (!value) return '';
        const url = String(value);
        if (/^https?:\/\//i.test(url) || url.startsWith('/media/')) return url;
        if (/^[a-z][a-z\d+.-]*:/i.test(url) || url.startsWith('//')) return '';
        return url.startsWith('media/') ? '/' + url : '/media/' + url;
    }
}
document.addEventListener('DOMContentLoaded', () => { window.creationCenter = new CreationCenter(); });
