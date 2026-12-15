// 用户创作页面JavaScript

class UserCreation {
    constructor() {
        this.currentPage = 1;
        this.pageSize = 10;
        this.currentSort = 'latest';
        this.currentCategory = 'all';
        this.creations = [];
        this.isLoading = false;
        this.hasMore = true;
        this.isMuted = true; // 默认静音
        this.currentUser = null;
        
        this.init();
    }

    async init() {
        this.initEventListeners();
        this.initStatsUpdate();
        // 认证真相：后端 session（同时由 auth.js 同步 localStorage 展示缓存）
        let isLoggedIn = false;
        try {
            if (typeof window.getCurrentUser === 'function') {
                this.currentUser = await window.getCurrentUser();
                isLoggedIn = !!this.currentUser;
            } else if (typeof window.checkLoginStatus === 'function') {
                isLoggedIn = await window.checkLoginStatus();
            }
        } catch (error) {
            console.warn('检查登录状态失败:', error);
            isLoggedIn = false;
            this.currentUser = null;
        }
        
        // 无论是否登录都加载基础数据
        // 加载统计数据
        await this.loadStatistics();
        
        // 加载用户个人统计数据（如果是创作者中心页面且已登录）
        if (window.location.pathname.includes('creation-center') && isLoggedIn) {
            await this.loadUserStatistics();
        }
        
        // 加载初始数据
        await this.loadCreations();
        await this.openLinkedCreation();
        
        // 加载热门标签
        await this.loadTrendingTags();
        
        // 加载非遗项目列表
        await this.loadHeritageList();
        
        // 浏览作品不要求登录；发布、关注和评论仍在操作时检查权限。
    }

    async openLinkedCreation() {
        const id = new URLSearchParams(window.location.search).get('creation');
        if (!id || !/^\d+$/.test(id)) return;
        try {
            let work = this.creations.find(item => String(item.id) === id);
            if (!work) {
                const response = await fetch(`/api/creations/${encodeURIComponent(id)}/`);
                if (!response.ok) throw new Error('这件作品暂时无法查看');
                work = await response.json();
            }
            this.creations = [work, ...this.creations.filter(item => String(item.id) !== id)];
            this.renderCreations();
        } catch (error) { this.showError(error.message); }
    }

    initEventListeners() {
        // 防止重复绑定事件监听器
        if (this.eventListenersBound) {
            console.log('事件监听器已经绑定，跳过');
            return;
        }
        this.eventListenersBound = true;

        // 在窄屏横向导航中保持当前栏目可见。
        const navigation = document.querySelector('body > nav');
        const revealCurrentSection = () => {
            const active = navigation?.querySelector('.active');
            if (!active || navigation.scrollWidth <= navigation.clientWidth) return;
            const item = active.getBoundingClientRect(), bounds = navigation.getBoundingClientRect();
            if (item.left < bounds.left || item.right > bounds.right) {
                navigation.scrollLeft += item.left - bounds.left - (bounds.width - item.width) / 2;
            }
        };
        revealCurrentSection();
        this.navigationObserver = new ResizeObserver(revealCurrentSection);
        if (navigation) this.navigationObserver.observe(navigation);
        document.getElementById('clearTagFilter').onclick = () => {
            this.currentTag = '';
            this.currentPage = 1;
            this.loadCreations();
        };

        document.getElementById('creationMenuToggle').onclick = () => this.setNavigationOpen(!document.querySelector('.creation-shell').classList.contains('is-navigation-open'));
        document.getElementById('closeCreationRail').onclick = () => this.setNavigationOpen(false);
        document.getElementById('creationRailBackdrop').onclick = () => this.setNavigationOpen(false);
        const filter = document.getElementById('creationFilter');
        document.addEventListener('click', event => { if (!filter.contains(event.target)) filter.open = false; });
        document.addEventListener('keydown', event => {
            if (event.key === 'Escape') {
                if (filter.open) { filter.open = false; filter.querySelector('summary').focus(); }
                this.setNavigationOpen(false);
            }
        });

        // 发布创作按钮
        document.getElementById('createBtn').addEventListener('click', async () => {
            this.setNavigationOpen(false);
            await this.openCreationModal();
        });

        // 创作者中心按钮
        document.getElementById('creatorCenterBtn').addEventListener('click', async () => {
            await this.openCreatorCenter();
        });

        // 模态框关闭按钮
        document.getElementById('closeModal').addEventListener('click', () => {
            this.closeCreationModal();
        });

        // 取消按钮
        document.getElementById('cancelBtn').addEventListener('click', () => {
            this.closeCreationModal();
        });

        // 提交按钮
        document.getElementById('submitBtn').addEventListener('click', () => {
            this.submitCreation();
        });

        // 文件上传预览
        document.getElementById('creationFile').addEventListener('change', (e) => {
            this.previewFile(e.target.files[0]);
        });

        // 标签输入
        document.getElementById('tagInput').addEventListener('input', (e) => {
            this.handleTagInput(e.target.value);
        });

        // 排序按钮
        document.querySelectorAll('.sort-btn').forEach(btn => {
            btn.addEventListener('click', (e) => {
                this.handleSortChange(e.currentTarget.dataset.sort);
            });
        });

        // 分类按钮
        document.querySelectorAll('.category-btn').forEach(btn => {
            btn.addEventListener('click', (e) => {
                this.handleCategoryChange(e.currentTarget.dataset.category);
            });
        });



        // 点击模态框外部关闭
        document.getElementById('creationModal').addEventListener('click', (e) => {
            if (e.target.id === 'creationModal') {
                this.closeCreationModal();
            }
        });
        document.getElementById('creationModal').addEventListener('keydown', event => {
            if (event.key === 'Escape') this.closeCreationModal();
            if (event.key !== 'Tab') return;
            const fields = [...event.currentTarget.querySelectorAll('button, input, textarea, select')]
                .filter(field => !field.disabled && field.offsetParent !== null);
            const first = fields[0], last = fields.at(-1);
            if (event.shiftKey && document.activeElement === first) {
                event.preventDefault(); last.focus();
            } else if (!event.shiftKey && document.activeElement === last) {
                event.preventDefault(); first.focus();
            }
        });
        document.addEventListener('keydown', event => {
            if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
            if (document.getElementById('creationFilter').open || document.querySelector('.is-navigation-open')) return;
            if (!this.creations.length || this.isLoading || document.fullscreenElement || event.altKey || event.ctrlKey || event.metaKey) return;
            if (event.target.closest('input, textarea, select, video, audio, .work-article, [role="dialog"], .modal-overlay')) return;
            event.preventDefault();
            event.key === 'ArrowDown' ? this.nextVideo() : this.prevVideo();
        });
    }

    setNavigationOpen(open) {
        const shell = document.querySelector('.creation-shell');
        const wasOpen = shell.classList.contains('is-navigation-open');
        shell.classList.toggle('is-navigation-open', open);
        document.getElementById('creationRailBackdrop').hidden = !open;
        document.getElementById('creationMenuToggle').setAttribute('aria-expanded', String(open));
        if (open) document.getElementById('closeCreationRail').focus();
        else if (wasOpen) document.getElementById('creationMenuToggle').focus();
    }

    async loadCreations() {
        const requestId = this.loadRequestId = (this.loadRequestId || 0) + 1;
        this.isLoading = true;
        this.showLoadingSkeleton();

        try {
            // 构建查询参数
            let queryParams = new URLSearchParams({
                page: this.currentPage,
                size: this.pageSize,
                sort: this.currentSort,
                category: this.currentCategory,
                status: 'published'
            });
            
            // 添加标签筛选
            if (this.currentTag) {
                queryParams.append('tag', this.currentTag);
            }
            
            // 加载创作内容
            const response = await fetch(`/api/creations/?${queryParams.toString()}`);
            
            if (!response.ok) {
                throw new Error('加载创作内容失败');
            }

            const data = await response.json();
            let creations = data.results || [];
            
            // 如果用户已登录，获取用户的点赞状态
            if (this.isAuthenticated = await window.checkLoginStatus()) {
                try {
                    // 使用正确的API端点获取用户的点赞记录
                    const likesResponse = await fetch('/api/creation-likes/');
                    if (likesResponse.ok) {
                        const likedCreations = await likesResponse.json();
                        const likedIds = new Set();
                        
                        // 处理返回的数据格式，兼容多种可能的结构
                        const likesData = Array.isArray(likedCreations) ? likedCreations : (likedCreations.results || []);
                        likesData.forEach(item => {
                            // 从点赞记录中获取创作ID
                            const creationId = item.creation?.id || item.creation_id;
                            if (creationId) {
                                likedIds.add(creationId);
                            }
                        });
                        
                        // 将点赞状态合并到创作数据中
                        if (likedIds.size > 0) {
                            creations = creations.map(creation => ({
                                ...creation,
                                is_liked: likedIds.has(creation.id),
                                liked: likedIds.has(creation.id)
                            }));
                        }
                    }
                } catch (error) {
                    console.error('获取点赞状态失败:', error);
                    // 即使获取点赞状态失败，也继续渲染创作列表
                }
            }
            
            if (requestId !== this.loadRequestId) return;
            if (this.currentPage === 1) {
                this.creations = creations;
            } else {
                this.creations = [...this.creations, ...creations];
            }
            
            this.hasMore = Boolean(data.next);
            this.renderCreations();
            
        } catch (error) {
            if (requestId !== this.loadRequestId) return;
            console.error('加载创作内容失败:', error);
            this.renderFeedError();
        } finally {
            if (requestId === this.loadRequestId) {
                this.isLoading = false;
                document.getElementById('creationList').setAttribute('aria-busy', 'false');
            }
        }
    }

    async loadMoreCreations() {
        if (this.isLoading || !this.hasMore) return;
        
        this.currentPage++;
        await this.loadCreations();
    }

    async loadTrendingTags() {
        // 限制热门标签的请求频率，避免频繁请求
        if (this.lastTagsRequest && Date.now() - this.lastTagsRequest < 60000) {
            console.log('热门标签请求过于频繁，跳过本次请求');
            return;
        }
        
        this.lastTagsRequest = Date.now();
        
        try {
            const response = await fetch('/api/creations/trending_tags/');
            
            if (response.ok) {
                const tags = await response.json();
                this.renderTrendingTags(tags);
            }
        } catch (error) {
            console.error('加载热门标签失败:', error);
        }
    }

    async loadHeritageList() {
        try {
            // 使用heritageAPI.getAllItems获取非遗项目列表
            const response = await window.heritageAPI.getAllItems();
            const heritageList = response.results || [];
            this.renderHeritageSelect(heritageList);
        } catch (error) {
            console.error('加载非遗项目列表失败:', error);
        }
    }

    async loadStatistics() {
        try {
            // 加载创作统计数据
            const response = await fetch('/api/creations/statistics/');
            
            if (response.ok) {
                const stats = await response.json();
                this.renderStatistics(stats);
            }
        } catch (error) {
            console.error('加载统计数据失败:', error);
            // 设置默认值
            this.renderStatistics({ total: 0, today: 0 });
        }
    }

    async loadUserStatistics() {
        console.log('loadUserStatistics方法已禁用，避免大量重复请求');
        // 直接返回，不发送任何API请求
        return;
    }

    renderStatistics(stats) {
        console.log('更新统计数据:', stats);
        
        const totalElement = document.getElementById('totalCreations');
        const todayElement = document.getElementById('todayCreations');
        const viewsElement = document.getElementById('totalViews');
        const likesElement = document.getElementById('totalLikes');
        
        if (totalElement) {
            totalElement.textContent = stats.total || stats.total_creations || 0;
        }
        
        if (todayElement) {
            todayElement.textContent = stats.today || 0;
        }
        
        if (viewsElement) {
            viewsElement.textContent = stats.total_views || stats.views || 0;
        }
        
        if (likesElement) {
            likesElement.textContent = stats.total_likes || stats.likes || 0;
        }
        
        // 确保创作卡片中的统计数据也得到更新
        this.creations.forEach(creation => {
            const viewsEl = document.querySelector(`.stat-views[data-id="${creation.id}"]`);
            const likesEl = document.querySelector(`.stat-likes[data-id="${creation.id}"]`);
            const commentsEl = document.querySelector(`.stat-comments[data-id="${creation.id}"]`);
            
            if (viewsEl) {
                viewsEl.textContent = creation.view_count || 0;
            }
            if (likesEl) {
                likesEl.textContent = creation.like_count || 0;
            }
            if (commentsEl) {
                commentsEl.textContent = creation.comment_count || 0;
            }
        });
    }

    renderUserStatistics(userStats) {
        // 这里可以添加用户个人统计数据的渲染逻辑
        // 如果有专门的个人统计显示区域
        console.log('用户个人统计数据:', userStats);
    }

    escapeText(value) {
        return Sanitizer.escapeText(value);
    }

    mediaUrl(value) {
        if (!value) return '';
        const url = String(value);
        if (/^https?:\/\//i.test(url) || url.startsWith('/media/')) return this.escapeText(url);
        if (/^[a-z][a-z\d+.-]*:/i.test(url) || url.startsWith('//')) return '';
        return this.escapeText(url.startsWith('media/') ? `/${url}` : `/media/${url}`);
    }

    stopPlayback() {
        document.querySelectorAll('#creationList video, #creationList audio').forEach(media => media.pause());
    }

    renderCreations() {
        this.stopPlayback();
        const container = document.getElementById('creationList');
        if (!this.creations.length) {
            const filtered = this.currentCategory !== 'all' || this.currentTag;
            container.innerHTML = `<div class="creation-empty"><i class="far fa-images" aria-hidden="true"></i><h2>${filtered ? '没有符合条件的作品' : '还没有创作作品'}</h2><p>${filtered ? '换个分类，看看其他创作者的分享。' : '分享一次体验、一张照片，或一段非遗故事。'}</p><button class="surface-button" id="feedEmptyAction">${filtered ? '查看全部作品' : '发布创作'}</button></div>`;
            container.querySelector('#feedEmptyAction').onclick = () => filtered ? this.resetFeed() : this.openCreationModal();
            return;
        }
        container.innerHTML = `
            <div class="work-viewer">
                <div class="work-stage" id="videoFeed" tabindex="0" aria-label="作品展示，使用上下方向键切换">
                    ${this.creations.map((creation, index) => `<div class="video-item ${index === 0 ? 'active' : ''}" data-id="${creation.id}" data-type="${this.escapeText(creation.type)}" ${index ? 'hidden' : ''}>${this.renderMedia(creation)}</div>`).join('')}

                </div>
                <div class="work-caption">
                    <div class="work-byline"><img id="currentUserAvatar" src="../static/common/default-avatar.png" alt="" class="work-avatar"><strong id="currentUsername"></strong><span id="workDate"></span><span class="work-views" id="workViews"></span><button id="followBtn" class="work-follow">+ 关注</button></div>
                    <h2 id="workTitle" aria-live="polite"></h2>
                    <div class="work-description"><p id="workDescription"></p><button id="expandDescription" aria-expanded="false" hidden>展开说明</button></div>
                    <div id="workTags" class="work-tags"></div>
                </div>
                <div class="work-bottom"><div class="work-actions" aria-label="作品互动">
                    <button class="interaction-btn like-btn" aria-label="点赞" aria-pressed="false"><i class="fas fa-heart" aria-hidden="true"></i><span id="likeCount">0</span></button>
                    <button class="interaction-btn comment-btn" aria-label="查看评论"><i class="fas fa-comment" aria-hidden="true"></i><span id="commentCount">0</span></button>
                    <button class="interaction-btn collect-btn" aria-label="收藏" aria-pressed="false"><i class="fas fa-bookmark" aria-hidden="true"></i><span>收藏</span></button>
                    <button class="interaction-btn share-btn" aria-label="分享作品"><i class="fas fa-share" aria-hidden="true"></i><span>分享</span></button>
                </div>
                <div class="work-stepper"><button id="previousWork" aria-label="上一件作品" title="上一件作品（↑）"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="m6 14 6-6 6 6"/></svg></button><button id="nextWork" aria-label="下一件作品" title="下一件作品（↓）"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="m6 10 6 6 6-6"/></svg></button></div>
                </div>
            </div>`;
        container.querySelector('#previousWork').onclick = () => this.prevVideo();
        container.querySelector('#nextWork').onclick = () => this.nextVideo();
        container.querySelector('#expandDescription').onclick = event => {
            const expanded = event.currentTarget.getAttribute('aria-expanded') !== 'true';
            event.currentTarget.setAttribute('aria-expanded', String(expanded));
            event.currentTarget.textContent = expanded ? '收起说明' : '展开说明';
            document.getElementById('workDescription').classList.toggle('expanded', expanded);
        };
        this.initVideoInteraction();
        this.initMediaFeedback();
        this.updateInteractiveBar(0);
    }

    resetFeed() {
        this.currentTag = '';
        this.handleCategoryChange('all');
    }

    renderFeedError() {
        const container = document.getElementById('creationList');
        container.innerHTML = '<div class="creation-empty" role="alert"><i class="fas fa-cloud" aria-hidden="true"></i><h2>作品暂时没有加载出来</h2><p>请检查网络后重试，当前筛选条件会保留。</p><button class="surface-button" id="retryFeed">重新加载</button></div>';
        container.querySelector('#retryFeed').onclick = () => this.loadCreations();
    }

    initMediaFeedback() {
        document.querySelectorAll('.video-item video, .video-item img, .video-item audio').forEach(media => {
            const showError = () => {
                const item = media.closest('.video-item');
                if (item.querySelector('.media-unavailable')) return;
                const message = document.createElement('div');
                message.className = 'media-unavailable';
                message.setAttribute('role', 'status');
                message.innerHTML = '<i class="far fa-image" aria-hidden="true"></i><p>媒体暂时无法播放或显示</p><button class="surface-button">重试</button>';
                message.querySelector('button').onclick = () => {
                    message.remove();
                    if (media.tagName === 'IMG') media.src = media.getAttribute('src');
                    else media.load();
                };
                item.appendChild(message);
            };
            media.addEventListener('error', showError);
            if (media.error || (media.tagName === 'IMG' && media.complete && !media.naturalWidth)) showError();
        });
    }

    renderMedia(creation) {
        const title = this.escapeText(creation.title);
        const description = this.escapeText(creation.description);
        const cover = this.mediaUrl(creation.thumbnail || creation.image_url);
        switch (creation.type) {
            case 'video':
                return `<video class="creation-video" controls muted loop playsinline preload="metadata" ${cover ? `poster="${cover}"` : ''} src="${this.mediaUrl(creation.video_url)}" aria-label="${title}">您的浏览器不支持视频播放。</video>`;
            case 'photo':
                return `<img class="creation-image" src="${this.mediaUrl(creation.image_url)}" alt="${title}">`;
            case 'music':
                return `<div class="work-audio"><div class="audio-art">${cover ? `<img src="${cover}" alt="${title}">` : '<i class="fas fa-music" aria-hidden="true"></i>'}</div><span>音乐作品</span><h2>${title}</h2><audio controls preload="none" src="${this.mediaUrl(creation.audio_url)}" aria-label="${title}"></audio></div>`;
            default:
                return `<article class="work-article" tabindex="0" aria-label="文章正文"><span>创作手记</span><h2>${title}</h2><div>${description}</div></article>`;
        }
    }

    renderTrendingTags(tags) {
        const container = document.getElementById('trendingTags');
        container.replaceChildren();
        tags.slice(0, 5).forEach(tag => {
            const button = document.createElement('button');
            button.type = 'button';
            button.textContent = `# ${String(tag.name).replace(/^#+\s*/, '')}`;
            button.onclick = () => this.filterByTag(tag.name);
            container.appendChild(button);
        });
        container.closest('.rail-tags').hidden = !tags.length;
    }

    renderHeritageSelect(heritageList) {
        const select = document.getElementById('heritageSelect');
        select.innerHTML = '<option value="">请选择关联的非遗项目</option>' + 
            heritageList.map(heritage => `
                <option value="${Number(heritage.id) || ''}">${this.escapeText(heritage.name)}</option>
            `).join('');
    }

    async openCreationModal() {
        // 检查用户是否已登录
        const isLoggedIn = await window.checkLoginStatus();
        if (!isLoggedIn) {
            this.showLoginPrompt('发布创作');
            return;
        }
        
        document.getElementById('creationModal').style.display = 'block';
        this.resetModalForm();
        document.getElementById('creationTitle').focus();
    }

    closeCreationModal() {
        document.getElementById('creationModal').style.display = 'none';
        this.resetModalForm();
        document.getElementById('createBtn').focus();
    }

    async openCreatorCenter() {
        // 检查用户是否已登录
        if (!await window.checkLoginStatus()) {
            this.showLoginPrompt('访问创作者中心');
            return;
        }
        
        // 跳转到创作者中心页面
        window.location.href = 'creation-center.html';
    }

    async handleEmptyStateCreate() {
        await this.openCreationModal();
    }

    resetModalForm() {
        document.getElementById('creationTitle').value = '';
        document.getElementById('creationContent').value = '';
        document.getElementById('creationFile').value = '';
        document.getElementById('fileName').textContent = '未选择文件';
        document.getElementById('filePreview').innerHTML = '';
        document.getElementById('selectedTags').innerHTML = '';
        document.getElementById('heritageSelect').value = '';
        window.UnifiedSelect?.refresh();
    }

    previewFile(file) {
        if (!file) return;

        const fileName = document.getElementById('fileName');
        const preview = document.getElementById('filePreview');
        
        fileName.textContent = file.name;
        preview.innerHTML = '';

        // 添加文件验证提示
        let validationMessage = '';
        
        // 文件大小验证（50MB限制）
        const maxSize = 50 * 1024 * 1024; // 50MB
        if (file.size > maxSize) {
            validationMessage = '<div style="color: red;"><i class="fa-solid fa-circle-xmark"></i> 文件大小超过50MB限制</div>';
        }
        
        // 文件类型验证
        const allowedTypes = {
            'video': ['video/mp4', 'video/avi', 'video/quicktime'],
            'photo': ['image/jpeg', 'image/jpg', 'image/png', 'image/gif'],
            'music': ['audio/mpeg', 'audio/wav']
        };
        
        let fileType = 'article';
        if (file.type.startsWith('video/')) {
            fileType = 'video';
        } else if (file.type.startsWith('image/')) {
            fileType = 'photo';
        } else if (file.type.startsWith('audio/')) {
            fileType = 'music';
        }
        
        if (fileType !== 'article' && allowedTypes[fileType]) {
            if (!allowedTypes[fileType].includes(file.type)) {
                const supportedFormats = allowedTypes[fileType].map(t => t.split('/')[1]).join(', ');
                validationMessage += `<div style="color: red;"><i class="fa-solid fa-circle-xmark"></i> 不支持的格式。${this.getTypeLabel(fileType)}类型支持: ${supportedFormats}</div>`;
            } else {
                validationMessage += `<div style="color: green;"><i class="fa-solid fa-circle-check"></i> 文件格式验证通过</div>`;
            }
        }
        
        // 显示文件信息
        const fileSize = (file.size / (1024 * 1024)).toFixed(2);
        const fileInfo = `<div style="margin-bottom: 10px;">
            <strong>文件信息:</strong><br>
            名称: ${this.escapeText(file.name)}<br>
            大小: ${fileSize}MB<br>
            类型: ${this.escapeText(file.type)}
            ${validationMessage}
        </div>`;
        
        preview.innerHTML = fileInfo;

        if (file.type.startsWith('image/')) {
            const reader = new FileReader();
            reader.onload = (e) => {
                preview.innerHTML = fileInfo + `<img src="${e.target.result}" alt="预览" style="max-width: 100%; max-height: 300px;">`;
            };
            reader.readAsDataURL(file);
        } else if (file.type.startsWith('video/')) {
            const reader = new FileReader();
            reader.onload = (e) => {
                preview.innerHTML = fileInfo + `
                    <video controls style="width: 100%; max-height: 300px;">
                        <source src="${e.target.result}" type="${this.escapeText(file.type)}">
                        您的浏览器不支持视频播放
                    </video>
                `;
            };
            reader.readAsDataURL(file);
        }
    }

    handleTagInput(value) {
        // 实现标签建议功能
        const suggestedTags = document.getElementById('suggestedTags');
        
        if (value.length > 1) {
            // 这里可以调用API获取标签建议
            suggestedTags.style.display = 'block';
            suggestedTags.replaceChildren();
            const suggestion = document.createElement('div');
            suggestion.className = 'suggested-tag';
            suggestion.textContent = `添加 "${value}"`;
            suggestion.addEventListener('click', () => this.addTag(value));
            suggestedTags.appendChild(suggestion);
        } else {
            suggestedTags.style.display = 'none';
        }
    }

    addTag(tagName) {
        const selectedTags = document.getElementById('selectedTags');
        const tagInput = document.getElementById('tagInput');
        
        if (!tagName.trim()) return;
        
        selectedTags.insertAdjacentHTML('beforeend', `
            <span class="selected-tag">
                ${this.escapeText(tagName)}
                <span class="remove-tag">×</span>
            </span>
        `);
        const added = selectedTags.lastElementChild;
        if (added) added.querySelector('.remove-tag').addEventListener('click', () => added.remove());
        
        tagInput.value = '';
        document.getElementById('suggestedTags').style.display = 'none';
    }

    async submitCreation() {
        // 检查用户是否已登录
        const isLoggedIn = await window.checkLoginStatus();
        if (!isLoggedIn) {
            this.showLoginPrompt('发布创作');
            this.closeCreationModal();
            return;
        }
        
        const title = document.getElementById('creationTitle').value.trim();
        const content = document.getElementById('creationContent').value.trim();
        const file = document.getElementById('creationFile').files[0];
        const heritageId = document.getElementById('heritageSelect').value;
        
        // 根据文件类型自动识别创作类型
        let type = 'article'; // 默认为文章
        if (file) {
            const fileType = file.type;
            if (fileType.startsWith('video/')) {
                type = 'video';
            } else if (fileType.startsWith('image/')) {
                type = 'photo';
            } else if (fileType.startsWith('audio/')) {
                type = 'music';
            }
        }
        
        // 获取选中的标签
        const selectedTags = Array.from(document.querySelectorAll('.selected-tag'))
            .map(tag => tag.textContent.replace('×', '').trim());

        // 验证表单
        if (!title || title.length < 5 || title.length > 50) {
            this.showError('标题长度应在5-50字之间');
            return;
        }

        if (!content) {
            this.showError('请填写创作内容');
            return;
        }

        // 文件大小验证（50MB限制）
        if (file) {
            const maxSize = 50 * 1024 * 1024; // 50MB
            if (file.size > maxSize) {
                this.showError('文件大小不能超过50MB');
                return;
            }
            
            // 文件类型验证
            const allowedTypes = {
                'video': ['video/mp4', 'video/avi', 'video/quicktime'],
                'photo': ['image/jpeg', 'image/jpg', 'image/png', 'image/gif'],
                'music': ['audio/mpeg', 'audio/wav']
            };
            
            let fileType = 'article';
            if (file.type.startsWith('video/')) {
                fileType = 'video';
            } else if (file.type.startsWith('image/')) {
                fileType = 'photo';
            } else if (file.type.startsWith('audio/')) {
                fileType = 'music';
            }
            
            if (fileType !== 'article' && allowedTypes[fileType]) {
                if (!allowedTypes[fileType].includes(file.type)) {
                    this.showError(`不支持的文件格式。${this.getTypeLabel(fileType)}类型支持: ${allowedTypes[fileType].map(t => t.split('/')[1]).join(', ')}`);
                    return;
                }
            }
        }

        try {
            // 获取CSRF token
            const csrfToken = await this.getCSRFToken();
            if (!csrfToken) {
                throw new Error('无法获取安全令牌，请刷新页面重试');
            }

            const formData = new FormData();
            formData.append('title', title);
            formData.append('description', content);
            formData.append('type', type);
            formData.append('tags', JSON.stringify(selectedTags));
            
            if (heritageId) {
                formData.append('heritage_id', heritageId);
            }
            
            if (file) {
                formData.append('media_file', file);
            }

            const response = await fetch('/api/creations/', {
                method: 'POST',
                body: formData,
                headers: {
                    'X-CSRFToken': csrfToken
                }
            });

            if (response.status === 401 || response.status === 403) {
                this.showLoginPrompt('发布创作');
                this.closeCreationModal();
                return;
            }

            if (response.ok) {
                this.showSuccess('创作发布成功！');
                this.closeCreationModal();
                this.refreshCreations();
                // 重新加载统计数据
                await this.loadStatistics();
                
                // 通知创作者中心更新数据（如果当前在创作者中心页面）
                if (window.location.pathname.includes('creation-center')) {
                    console.log('当前在创作者中心页面，通知更新数据');
                    // 如果creationCenter实例存在，调用其refresh方法
                    if (window.creationCenter) {
                        window.creationCenter.refreshAllData();
                    }
                }
            } else {
                const error = await response.json();
                throw new Error(error.message || '发布失败');
            }

        } catch (error) {
            console.error('发布创作失败:', error);
            this.showError('发布失败：' + error.message);
        }
    }

    async handleLike(creationId) {
        // 检查用户是否已登录
        const isLoggedIn = await window.checkLoginStatus();
        if (!isLoggedIn) {
            this.showLoginPrompt('点赞');
            return;
        }
        
        try {
            // 获取CSRF token
            const csrfToken = await this.getCSRFToken();
            if (!csrfToken) {
                console.error('无法获取安全令牌，点赞失败');
                this.showError('无法获取安全令牌，请刷新页面后重试');
                return;
            }

            console.log('发送点赞请求，creationId:', creationId, 'CSRF Token:', csrfToken);

            const response = await fetch(`/api/creation-likes/toggle/`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': csrfToken
                },
                body: JSON.stringify({ creation_id: creationId })
            });

            console.log('点赞响应状态:', response.status);

            if (response.ok) {
                const result = await response.json();
                console.log('点赞成功，结果:', result);
                
                // 更新UI显示
                const videoItem = document.querySelector(`.video-item[data-id="${creationId}"]`);
                if (videoItem && this.creations[this.currentVideoIndex]?.id === creationId) {
                    // 更新抖音风格界面的点赞按钮
                    const likeBtn = document.querySelector('.interaction-btn.like-btn');
                    const likeCount = document.getElementById('likeCount');
                    
                    if (likeBtn) {
                        likeBtn.className = `interaction-btn like-btn ${result.liked ? 'active' : ''}`;
                        likeBtn.setAttribute('aria-pressed', String(Boolean(result.liked)));
                    }
                    
                    if (likeCount) {
                        likeCount.textContent = result.like_count || 0;
                    }
                }
                
                // 更新本地创作数据
                const creationIndex = this.creations.findIndex(c => c.id === creationId);
                if (creationIndex !== -1) {
                    this.creations[creationIndex].is_liked = result.liked;
                    this.creations[creationIndex].liked = result.liked;
                    this.creations[creationIndex].like_count = result.like_count;
                }
                
                this.showSuccess(result.message || (result.liked ? '点赞成功' : '取消点赞成功'));
                // 重新加载统计数据
                await this.loadStatistics();
                
                // 通知创作者中心更新数据（如果当前在创作者中心页面）
                if (window.location.pathname.includes('creation-center')) {
                    console.log('当前在创作者中心页面，通知更新数据');
                    // 如果creationCenter实例存在，调用其refresh方法
                    if (window.creationCenter) {
                        window.creationCenter.refreshAllData();
                    }
                }
            } else {
                const errorText = await response.text();
                console.error('点赞失败响应:', errorText);
                let errorMessage = '点赞失败';
                try {
                    const errorData = JSON.parse(errorText);
                    errorMessage = errorData.error || errorData.message || '点赞失败';
                } catch (e) {
                    errorMessage = `点赞失败 (${response.status})`;
                }
                this.showError(errorMessage);
            }
        } catch (error) {
            console.error('点赞失败:', error);
            this.showError('点赞失败，请检查网络连接后重试');
        }
    }

    async handleComment(creationId, { refresh = false } = {}) {
        if (!refresh && this.closeCommentsPanel && this.commentsCreationId === creationId) {
            this.closeCommentsPanel();
            return;
        }
        const requestId = this.commentsRequestId = (this.commentsRequestId || 0) + 1;
        const isLoggedIn = await window.checkLoginStatus();
        if (requestId !== this.commentsRequestId) return;
        if (!isLoggedIn) {
            if (refresh) this.closeCommentsPanel?.({ restoreFocus: false });
            this.showLoginPrompt('评论');
            return;
        }
        if (this.commentsPanelElement) {
            this.commentsPanelElement.setAttribute('aria-busy', 'true');
            this.commentsPanelElement.querySelector('.comments-list').innerHTML = '<p class="comments-empty" role="status">正在加载评论…</p>';
            this.commentsPanelElement.querySelector('.comments-form-section').inert = true;
        }
        try {
            const response = await fetch(`/api/creation-comments/?creation_id=${creationId}`);
            if (!response.ok) throw new Error('获取评论失败');
            const data = await response.json();
            if (requestId !== this.commentsRequestId) return;
            const comments = Array.isArray(data) ? data : (data.results || data.comments || []);
            await this.showCommentsModal(comments, creationId, { focus: !refresh });
        } catch (error) {
            if (requestId !== this.commentsRequestId) return;
            this.closeCommentsPanel?.({ restoreFocus: false });
            console.error('获取评论失败:', error);
            this.showError('获取评论失败，请稍后重试');
        }
    }

    renderComment(comment, currentUser) {
        const canDelete = currentUser && (currentUser.id === comment.user?.id || currentUser.is_staff);
        return `<div class="comment-item"><div class="comment-item-inner"><div class="comment-item-body"><div class="comment-item-meta"><span class="comment-item-author">${this.escapeText(comment.user?.username || '用户')}</span><span class="comment-item-time">${this.escapeText(this.formatDate(comment.created_at))}</span></div><p class="comment-item-text">${this.escapeText(comment.content)}</p></div>${canDelete ? `<button class="delete-comment-btn" data-comment-id="${comment.id}">删除</button>` : ''}</div></div>`;
    }

    async showCommentsModal(comments, creationId, { focus = true } = {}) {
        const modal = document.createElement('aside');
        this.closeCommentsPanel?.({ restoreFocus: false, keepRequest: true });
        modal.className = 'comments-modal';
        modal.id = 'creationComments';
        modal.setAttribute('role', 'complementary');
        modal.setAttribute('aria-labelledby', 'creationCommentsHeading');
        
        // getCurrentUser 是异步接口,必须 await;否则拿到 Promise,后续
        // currentUser.id/is_staff 为 undefined,删除按钮与权限判断恒失效。
        const currentUser = window.getCurrentUser ? await window.getCurrentUser() : null;
        
        modal.innerHTML = `
            <div class="comments-modal-content">
                <div class="comments-modal-header">
                    <h3 id="creationCommentsHeading">作品评论</h3>
                    <button id="closeComments" class="comments-close-btn" aria-label="关闭评论">&times;</button>
                </div>
                
                <div id="commentsList" class="comments-list">
                    ${comments.length === 0 ? 
                        '<p class="comments-empty">暂无评论，快来发表第一条评论吧</p>' :
                        comments.map(comment => this.renderComment(comment, currentUser)).join('')
                    }
                </div>
                
                <div class="comments-form-section">
                    <h4 class="comments-form-title">发表评论</h4>
                    <textarea id="newCommentContent" class="comments-form-textarea" placeholder="请输入您的评论..."></textarea>
                    <div class="comments-form-actions">
                        <button id="cancelNewComment" class="comments-cancel-btn">取消</button>
                        <button id="submitNewComment" class="comments-submit-btn">发布评论</button>
                    </div>
                </div>
            </div>
        `;
        
        const previousFocus = document.activeElement;
        const anchor = document.querySelector('.creation-browser');
        this.commentDrafts ||= new Map();
        modal.querySelector('#newCommentContent').value = this.commentDrafts.get(creationId) || '';
        const closeComments = ({ restoreFocus = true, keepRequest = false, saveDraft = true } = {}) => {
            if (saveDraft) this.commentDrafts.set(creationId, modal.querySelector('#newCommentContent').value);
            else this.commentDrafts.delete(creationId);
            modal.remove();
            if (this.closeCommentsPanel !== closeComments) return;
            anchor.classList.remove('has-comments');
            this.closeCommentsPanel = null;
            this.commentsPanelElement = null;
            this.commentsCreationId = null;
            if (!keepRequest) this.commentsRequestId = (this.commentsRequestId || 0) + 1;
            document.querySelector('.comment-btn')?.setAttribute('aria-expanded', 'false');
            if (restoreFocus) previousFocus?.focus();
        };
        this.closeCommentsPanel = closeComments;
        this.commentsPanelElement = modal;
        this.commentsCreationId = creationId;
        // 添加事件监听器
        modal.querySelector('#closeComments').addEventListener('click', () => {
            closeComments();
        });
        
        modal.querySelector('#cancelNewComment').addEventListener('click', () => {
            closeComments({ saveDraft: false });
        });
        
        modal.querySelector('#submitNewComment').addEventListener('click', async () => {
            const content = modal.querySelector('#newCommentContent').value.trim();
            if (!content) {
                this.showError('请输入评论内容');
                return;
            }
            
            try {
                const csrfToken = await this.getCSRFToken();
                const currentUser = window.getCurrentUser ? await window.getCurrentUser() : null;
                if (!currentUser) {
                    this.showError('请先登录');
                    return;
                }
                
                const response = await fetch('/api/creation-comments/', {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-CSRFToken': csrfToken
                    },
                    body: JSON.stringify({
                        creation_id: creationId,
                        user_id: currentUser.id,
                        content: content
                    })
                });
                
                if (response.ok) {
                    this.showSuccess('评论发布成功！');
                    closeComments({ saveDraft: false });
                    const creation = this.creations.find(item => item.id === creationId);
                    if (creation) {
                        creation.comment_count = (creation.comment_count || 0) + 1;
                        if (this.creations[this.currentVideoIndex]?.id === creationId) this.updateInteractiveBar(this.currentVideoIndex);
                    }
                    // 更新评论数
                    const card = document.querySelector(`[data-id="${creationId}"]`);
                    if (card) {
                        const commentCount = card.querySelector('.stat i.fa-comment + span');
                        if (commentCount) {
                            const currentCount = parseInt(commentCount.textContent) || 0;
                            commentCount.textContent = currentCount + 1;
                        }
                    }
                    // 重新加载统计数据
                    await this.loadStatistics();
                } else {
                    const error = await response.json();
                    this.showError(error.error || '评论发布失败');
                }
            } catch (error) {
                console.error('评论发布失败:', error);
                this.showError('评论发布失败，请稍后重试');
            }
        });
        
        // 删除评论按钮事件
        modal.querySelectorAll('.delete-comment-btn').forEach(btn => {
            btn.addEventListener('click', async (e) => {
                const commentId = e.target.dataset.commentId;
                if (confirm('确定要删除这条评论吗？')) {
                    await this.deleteComment(commentId, creationId, modal);
                }
            });
        });
        
        modal.addEventListener('keydown', event => {
            if (event.key === 'Escape') {
                event.stopPropagation();
                closeComments();
            }
        });
        anchor.appendChild(modal);
        anchor.classList.add('has-comments');
        const trigger = document.querySelector('.comment-btn');
        trigger?.setAttribute('aria-controls', 'creationComments');
        trigger?.setAttribute('aria-expanded', 'true');
        if (focus) modal.querySelector('#closeComments').focus({ preventScroll: true });
    }

    async deleteComment(commentId, creationId, modal) {
        try {
            const csrfToken = await this.getCSRFToken();
            const response = await fetch(`/api/creation-comments/${commentId}/`, {
                method: 'DELETE',
                headers: {
                    'X-CSRFToken': csrfToken
                }
            });

            if (response.ok) {
                this.showSuccess('评论删除成功！');
                // 重新加载评论列表
                try {
                    const reloadResponse = await fetch(`/api/creation-comments/?creation_id=${creationId}`);
                    if (reloadResponse.ok) {
                        const data = await reloadResponse.json();
                        const comments = Array.isArray(data) ? data : (data.results || []);
                        // 重新渲染评论列表
                        const commentsList = modal.querySelector('#commentsList');
                        const currentUser = window.getCurrentUser ? await window.getCurrentUser() : null;
                        
                        commentsList.innerHTML = comments.length === 0 ? 
                            '<p class="comments-empty">暂无评论</p>' :
                            comments.map(comment => this.renderComment(comment, currentUser)).join('');
                        
                        // 重新绑定删除按钮事件
                        commentsList.querySelectorAll('.delete-comment-btn').forEach(btn => {
                            btn.addEventListener('click', async (e) => {
                                const commentId = e.target.dataset.commentId;
                                if (confirm('确定要删除这条评论吗？')) {
                                    await this.deleteComment(commentId, creationId, modal);
                                }
                            });
                        });
                    }
                } catch (reloadError) {
                    console.error('重新加载评论失败:', reloadError);
                }
                
                // 更新评论数
                const card = document.querySelector(`[data-id="${creationId}"]`);
                if (card) {
                    const commentCount = card.querySelector('.stat i.fa-comment + span');
                    if (commentCount) {
                        const currentCount = parseInt(commentCount.textContent) || 0;
                        commentCount.textContent = Math.max(0, currentCount - 1);
                    }
                }
                
                // 重新加载统计数据
                await this.loadStatistics();
            } else {
                const error = await response.json();
                this.showError(error.error || '删除评论失败');
            }
        } catch (error) {
            console.error('删除评论失败:', error);
            this.showError('删除评论失败，请稍后重试');
        }
    }

    async handleShare(creationId) {
        // 检查用户是否已登录
        const isLoggedIn = await window.checkLoginStatus();
        if (!isLoggedIn) {
            this.showLoginPrompt('分享创作');
            return;
        }
        
        // 实现分享功能
        if (navigator.share) {
            navigator.share({
                title: '非遗创作分享',
                text: '看看这个有趣的非遗创作！',
                url: window.location.href
            });
        } else {
            // 复制链接到剪贴板
            navigator.clipboard.writeText(window.location.href).then(() => {
                this.showSuccess('链接已复制到剪贴板');
            });
        }
    }

    async handleManage(creationId) {
        // 检查用户是否已登录
        const isLoggedIn = await window.checkLoginStatus();
        if (!isLoggedIn) {
            this.showLoginPrompt('管理创作');
            return;
        }
        
        // 获取当前用户信息
        const currentUser = window.getCurrentUser ? await window.getCurrentUser() : null;
        if (!currentUser) {
            this.showError('请先登录');
            return;
        }

        // 获取创作详情
        try {
            const response = await fetch(`/api/creations/${creationId}/`);
            if (!response.ok) {
                throw new Error('获取创作详情失败');
            }
            const creation = await response.json();
            
            // 检查权限
            const canManage = currentUser.is_staff || (creation.user && creation.user.id === currentUser.id);
            if (!canManage) {
                this.showError('没有管理权限');
                return;
            }

            // 显示管理菜单
            this.showManageMenu(creation, currentUser);
        } catch (error) {
            console.error('获取创作详情失败:', error);
            this.showError('获取创作详情失败');
        }
    }

    showManageMenu(creation, currentUser) {
        // 创建管理菜单模态框
        const modal = document.createElement('div');
        modal.className = 'manage-modal';
        modal.style.cssText = `
            position: fixed;
            top: 0;
            left: 0;
            width: 100%;
            height: 100%;
            background: rgba(0,0,0,0.5);
            display: flex;
            align-items: center;
            justify-content: center;
            z-index: 1000;
        `;

        const isAdmin = currentUser.is_staff;
        const isAuthor = creation.user && creation.user.id === currentUser.id;

        modal.innerHTML = `
            <div class="manage-modal-content" style="
                background: white;
                padding: 30px;
                border-radius: 15px;
                max-width: 400px;
                width: 90%;
                box-shadow: 0 10px 30px rgba(0,0,0,0.3);
            ">
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 20px;">
                    <h3 style="margin: 0; color: #333;">创作管理</h3>
                    <button id="closeManage" style="
                        background: none;
                        border: none;
                        font-size: 24px;
                        cursor: pointer;
                        color: #999;
                    ">&times;</button>
                </div>

                <div style="margin-bottom: 20px;">
                    <h4 style="margin: 0 0 10px 0; color: #666;">${creation.title}</h4>
                    <p style="margin: 0; color: #999; font-size: 14px;">
                        作者: ${creation.user.display_name || creation.user.username}
                    </p>
                </div>

                <div style="display: flex; flex-direction: column; gap: 10px;">
                    ${isAuthor ? `
                        <button class="manage-btn" onclick="userCreation.editCreation(${creation.id})" style="
                            background: #4CAF50;
                            color: white;
                            border: none;
                            padding: 12px;
                            border-radius: 8px;
                            cursor: pointer;
                            font-size: 14px;
                            display: flex;
                            align-items: center;
                            gap: 8px;
                        ">
                            <i class="fas fa-edit"></i>
                            编辑创作
                        </button>
                    ` : ''}

                    ${isAdmin ? `
                        <button class="manage-btn" onclick="userCreation.toggleFeatured(${creation.id}, ${creation.is_featured})" style="
                            background: ${creation.is_featured ? '#ff9800' : '#2196F3'};
                            color: white;
                            border: none;
                            padding: 12px;
                            border-radius: 8px;
                            cursor: pointer;
                            font-size: 14px;
                            display: flex;
                            align-items: center;
                            gap: 8px;
                        ">
                            <i class="fas fa-star"></i>
                            ${creation.is_featured ? '取消精选' : '设为精选'}
                        </button>

                        <button class="manage-btn" onclick="userCreation.toggleRecommended(${creation.id}, ${creation.is_recommended})" style="
                            background: ${creation.is_recommended ? '#9C27B0' : '#673AB7'};
                            color: white;
                            border: none;
                            padding: 12px;
                            border-radius: 8px;
                            cursor: pointer;
                            font-size: 14px;
                            display: flex;
                            align-items: center;
                            gap: 8px;
                        ">
                            <i class="fas fa-thumbs-up"></i>
                            ${creation.is_recommended ? '取消推荐' : '设为推荐'}
                        </button>
                    ` : ''}

                    <button class="manage-btn" onclick="userCreation.deleteCreation(${creation.id})" style="
                        background: #f44336;
                        color: white;
                        border: none;
                        padding: 12px;
                        border-radius: 8px;
                        cursor: pointer;
                        font-size: 14px;
                        display: flex;
                        align-items: center;
                        gap: 8px;
                    ">
                        <i class="fas fa-trash"></i>
                        删除创作
                    </button>
                </div>
            </div>
        `;

        // 绑定关闭事件
        modal.querySelector('#closeManage').addEventListener('click', () => {
            document.body.removeChild(modal);
        });

        // 点击外部关闭
        modal.addEventListener('click', (e) => {
            if (e.target === modal) {
                document.body.removeChild(modal);
            }
        });

        document.body.appendChild(modal);
    }

    async editCreation(creationId) {
        // 编辑功能尚未开放:用中性提示,不用成功样式误导用户以为已完成
        this.showInfo('编辑功能暂未开放');
    }

    async toggleFeatured(creationId, isFeatured) {
        try {
            const csrfToken = await this.getCSRFToken();
            const response = await fetch(`/api/creations/${creationId}/${isFeatured ? 'unfeature' : 'feature'}/`, {
                method: 'POST',
                headers: {
                    'X-CSRFToken': csrfToken
                }
            });

            if (response.ok) {
                this.showSuccess(isFeatured ? '已取消精选' : '已设为精选');
                this.refreshCreations();
                document.querySelector('.manage-modal').remove();
            } else {
                const error = await response.json();
                this.showError(error.error || '操作失败');
            }
        } catch (error) {
            console.error('操作失败:', error);
            this.showError('操作失败，请稍后重试');
        }
    }

    async toggleRecommended(creationId, isRecommended) {
        try {
            const csrfToken = await this.getCSRFToken();
            const response = await fetch(`/api/creations/${creationId}/${isRecommended ? 'unrecommend' : 'recommend'}/`, {
                method: 'POST',
                headers: {
                    'X-CSRFToken': csrfToken
                }
            });

            if (response.ok) {
                this.showSuccess(isRecommended ? '已取消推荐' : '已设为推荐');
                this.refreshCreations();
                document.querySelector('.manage-modal').remove();
            } else {
                const error = await response.json();
                this.showError(error.error || '操作失败');
            }
        } catch (error) {
            console.error('操作失败:', error);
            this.showError('操作失败，请稍后重试');
        }
    }

    async deleteCreation(creationId) {
        if (confirm('确定要删除这个创作吗？此操作不可恢复。')) {
            try {
                const csrfToken = await this.getCSRFToken();
                const response = await fetch(`/api/creations/${creationId}/`, {
                    method: 'DELETE',
                    headers: {
                        'X-CSRFToken': csrfToken
                    }
                });

                if (response.ok) {
                    this.showSuccess('创作已删除');
                    this.refreshCreations();
                    document.querySelector('.manage-modal').remove();
                } else {
                    const error = await response.json();
                    this.showError(error.error || '删除失败');
                }
            } catch (error) {
                console.error('删除失败:', error);
                this.showError('删除失败，请稍后重试');
            }
        }
    }

    handleSortChange(sort) {
        this.setNavigationOpen(false);
        this.currentSort = sort;
        this.currentPage = 1;
        
        // 更新按钮状态
        document.querySelectorAll('.sort-btn').forEach(btn => {
            const active = btn.dataset.sort === sort;
            btn.classList.toggle('active', active);
            btn.setAttribute('aria-pressed', String(active));
        });
        
        this.loadCreations();
    }

    handleCategoryChange(category) {
        document.getElementById('creationFilter').open = false;
        document.getElementById('currentCategoryLabel').textContent = category === 'all' ? '全部作品' : this.getTypeLabel(category);
        this.currentCategory = category;
        this.currentPage = 1;
        
        // 更新按钮状态
        document.querySelectorAll('.category-btn').forEach(btn => {
            const active = btn.dataset.category === category;
            btn.classList.toggle('active', active);
            btn.setAttribute('aria-pressed', String(active));
        });
        
        this.loadCreations();
    }

    filterByTag(tag) {
        // 实现按标签筛选
        this.currentTag = tag;
        this.currentPage = 1;
        
        // 更新标签状态
        document.querySelectorAll('.creation-tag').forEach(tagEl => {
            tagEl.classList.remove('active');
        });
        
        // 加载筛选后的创作
        this.loadCreations();
    }
    
    initStatsUpdate() {
        // 禁用自动统计更新，避免大量重复请求导致服务器崩溃
        // 移除定时器，改为手动更新
        if (this.statsUpdateInterval) {
            clearInterval(this.statsUpdateInterval);
            this.statsUpdateInterval = null;
        }
        
        if (this.tagsUpdateInterval) {
            clearInterval(this.tagsUpdateInterval);
            this.tagsUpdateInterval = null;
        }
        
        console.log('自动统计更新已禁用，避免大量重复请求');
    }
    
    initViewportMonitoring() {
        // 初始化视口监控，使用IntersectionObserver API
        this.observer = new IntersectionObserver((entries) => {
            entries.forEach(entry => {
                const creationCard = entry.target;
                const mediaEl = creationCard.querySelector('.creation-media');
                
                if (entry.isIntersecting) {
                    // 元素进入视口，开始加载或播放
                    this.startMedia(mediaEl);
                } else {
                    // 元素离开视口，停止加载或播放
                    this.stopMedia(mediaEl);
                }
            });
        }, {
            root: null, // 使用视口作为根元素
            rootMargin: '0px', // 没有边距
            threshold: 0.1 // 当元素10%进入视口时触发
        });
        
        // 观察所有创作卡片
        document.querySelectorAll('.creation-card').forEach(card => {
            this.observer.observe(card);
        });
    }
    
    initVideoInteraction() {
        // 初始化视频交互
        this.currentVideoIndex = 0;
        
        // 初始化视频播放
        this.initVideoPlayback();
        
        // 初始化滑动切换
        this.initSwipeGesture();
        
        // 初始化指示器点击
        this.initIndicatorClick();
        
        // 初始化关注按钮
        this.initFollowButton();
    }
    
    initVideoPlayback() {
        document.querySelectorAll('.video-item video').forEach(video => {
            video.muted = this.isMuted;
            video.addEventListener('volumechange', () => { this.isMuted = video.muted; });
        });
        document.querySelector('.video-item.active video')?.play().catch(() => {});
    }

    initSwipeGesture() {
        const feed = document.getElementById('videoFeed');
        let wheelDistance = 0;
        let lastSwitch = 0;
        const isReading = target => target.closest('.work-article, audio, input, textarea, button');
        feed.addEventListener('wheel', event => {
            if (isReading(event.target) || document.fullscreenElement || event.ctrlKey) return;
            // Keep native controls (including volume and seeking) independent of feed switching.
            if (event.clientY > feed.getBoundingClientRect().bottom - 50) return;
            event.preventDefault();
            if (Date.now() - lastSwitch < 700) return;
            if (Math.sign(event.deltaY) !== Math.sign(wheelDistance)) wheelDistance = 0;
            wheelDistance += event.deltaY;
            if (Math.abs(wheelDistance) < 70) return;
            wheelDistance > 0 ? this.nextVideo() : this.prevVideo();
            wheelDistance = 0;
            lastSwitch = Date.now();
        }, { passive: false });
        let touch = null;
        feed.addEventListener('touchstart', event => {
            if (isReading(event.target) || event.touches.length !== 1 || event.touches[0].clientY > feed.getBoundingClientRect().bottom - 50) return;
            touch = { x: event.touches[0].clientX, y: event.touches[0].clientY };
        }, { passive: true });
        feed.addEventListener('touchend', event => {
            if (!touch) return;
            const deltaY = touch.y - event.changedTouches[0].clientY;
            const deltaX = touch.x - event.changedTouches[0].clientX;
            touch = null;
            if (Math.abs(deltaY) > 70 && Math.abs(deltaY) > Math.abs(deltaX) * 1.5) {
                deltaY > 0 ? this.nextVideo() : this.prevVideo();
            }
        }, { passive: true });
        feed.addEventListener('touchcancel', () => { touch = null; }, { passive: true });
    }

    handleSwipe(startY, endY) {
        const threshold = 50;
        const diff = startY - endY;
        
        if (Math.abs(diff) > threshold) {
            if (diff > 0) {
                // 向上滑动，下一个视频
                this.nextVideo();
            } else {
                // 向下滑动，上一个视频
                this.prevVideo();
            }
        }
    }
    
    initIndicatorClick() {
        // 初始化指示器点击
        const indicators = document.querySelectorAll('.indicator');
        indicators.forEach((indicator, index) => {
            indicator.addEventListener('click', () => {
                this.switchVideo(index);
            });
        });
    }
    
    initFollowButton() {
        // 初始化关注按钮
        const followBtn = document.getElementById('followBtn');
        if (followBtn) {
            // 检查是否是自己的创作
            const currentUser = this.currentUser;
            const currentUserId = currentUser ? (currentUser.id || currentUser.userId) : null;
            const creationUserId = this.creations[0].user && (this.creations[0].user.id || this.creations[0].user.userId);
            
            if (!currentUserId) {
                // 未登录，隐藏关注按钮
                followBtn.style.display = 'none';
            } else if (currentUserId && creationUserId && currentUserId === creationUserId) {
                // 是自己的创作，隐藏关注按钮
                followBtn.style.display = 'none';
            } else {
                // 不是自己的创作，显示关注按钮
                followBtn.style.display = 'inline-block';
                
                // 检查是否已关注
                const isFollowed = this.creations[0].user && this.creations[0].user.is_followed;
                followBtn.textContent = isFollowed ? '已关注' : '+ 关注';
            }
            
            // 使用onclick属性，避免重复绑定事件监听器
            followBtn.onclick = () => {
                const userId = this.creations[this.currentVideoIndex].user.id || this.creations[this.currentVideoIndex].user.userId;
                this.handleFollow(userId);
            };
        }
    }
    
    switchVideo(index, direction = Math.sign(index - this.currentVideoIndex)) {
        if (index < 0 || index >= this.creations.length || index === this.currentVideoIndex) return;
        const items = document.querySelectorAll('.video-item');
        if (!items[index]) return;
        const previous = items[this.currentVideoIndex];
        const incoming = items[index];
        const sequence = this.transitionSequence = (this.transitionSequence || 0) + 1;
        this.stopPlayback();
        items.forEach((item, position) => {
            item.getAnimations?.().forEach(animation => animation.cancel());
            item.classList.remove?.('leaving');
            item.classList.toggle('active', position === index);
            item.hidden = position !== index;
        });
        this.currentVideoIndex = index;
        const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
        if (incoming.animate && previous && !reduced) {
            previous.hidden = false;
            previous.classList.add('leaving');
            const options = { duration: 260, easing: 'cubic-bezier(.22,.61,.36,1)' };
            const enter = incoming.animate([{ opacity: .2, transform: `translateY(${direction * 7}%)` }, { opacity: 1, transform: 'translateY(0)' }], options);
            enter.finished.catch(() => {});
            const exit = previous.animate([{ opacity: 1, transform: 'translateY(0)' }, { opacity: 0, transform: `translateY(${-direction * 5}%)` }], options);
            const finish = () => {
                if (sequence !== this.transitionSequence) return;
                previous.hidden = true;
                previous.classList.remove('leaving');
            };
            exit.finished.then(finish, finish);
        }
        const media = incoming.querySelector('video');
        if (media) {
            media.muted = this.isMuted;
            media.play().catch(() => {});
        }
        this.updateInteractiveBar(index);
        if (this.closeCommentsPanel) this.handleComment(this.creations[index].id, { refresh: true });
        if (!reduced) {
            const caption = document.querySelector('.work-caption');
            caption?.getAnimations?.().forEach(animation => animation.cancel());
            const animation = caption?.animate?.([{ opacity: 0, transform: 'translateY(5px)' }, { opacity: 1, transform: 'translateY(0)' }], { duration: 180, easing: 'ease-out' });
            animation?.finished.catch(() => {});
        }
    }

    nextVideo() {
        // 下一个视频
        let nextIndex = this.currentVideoIndex + 1;
        if (nextIndex >= this.creations.length) {
            nextIndex = 0; // 循环
        }
        this.switchVideo(nextIndex, 1);
    }
    
    prevVideo() {
        // 上一个视频
        let prevIndex = this.currentVideoIndex - 1;
        if (prevIndex < 0) {
            prevIndex = this.creations.length - 1; // 循环
        }
        this.switchVideo(prevIndex, -1);
    }
    
    updateInteractiveBar(index) {
        // 更新互动栏内容
        const creation = this.creations[index];
        if (!creation) return;
        
        // 更新用户信息
        const userAvatar = document.getElementById('currentUserAvatar');
        const username = document.getElementById('currentUsername');
        const followBtn = document.getElementById('followBtn');
        
        if (userAvatar) {
            userAvatar.src = creation.user && creation.user.avatar ? creation.user.avatar : '../static/common/default-avatar.png';
        }
        
        if (username) {
            username.textContent = creation.user && creation.user.display_name ? creation.user.display_name : creation.user ? creation.user.username : '用户';
        }
        
        if (followBtn) {
            // 检查是否是自己的创作
            const currentUser = this.currentUser;
            const currentUserId = currentUser ? (currentUser.id || currentUser.userId) : null;
            const creationUserId = creation.user && (creation.user.id || creation.user.userId);
            
            if (!currentUserId) {
                // 未登录，隐藏关注按钮
                followBtn.style.display = 'none';
            } else if (currentUserId && creationUserId && currentUserId === creationUserId) {
                // 是自己的创作，隐藏关注按钮
                followBtn.style.display = 'none';
            } else {
                // 不是自己的创作，显示关注按钮
                followBtn.style.display = 'inline-block';
                
                // 检查是否已关注
                const isFollowed = creation.user && creation.user.is_followed;
                followBtn.textContent = isFollowed ? '已关注' : '+ 关注';
            }
            
            const userId = creation.user && (creation.user.id || creation.user.userId);
            if (userId) {
                followBtn.onclick = () => this.handleFollow(userId);
            }
        }
        
        // 更新互动按钮
        const likeBtn = document.querySelector('.interaction-btn.like-btn');
        const likeCount = document.getElementById('likeCount');
        const commentBtn = document.querySelector('.interaction-btn.comment-btn');
        const commentCount = document.getElementById('commentCount');
        const shareBtn = document.querySelector('.interaction-btn.share-btn');
        const collectBtn = document.querySelector('.interaction-btn.collect-btn');
        
        if (likeBtn) {
            likeBtn.className = `interaction-btn like-btn ${creation.is_liked || creation.liked ? 'active' : ''}`;
            likeBtn.onclick = () => this.handleLike(creation.id);
        }
        
        if (likeCount) {
            likeCount.textContent = creation.like_count || 0;
        }
        
        if (commentBtn) {
            commentBtn.onclick = () => this.handleComment(creation.id);
        }
        
        if (commentCount) {
            commentCount.textContent = creation.comment_count || 0;
        }
        
        if (shareBtn) {
            shareBtn.onclick = () => this.handleShare(creation.id);
        }
        
        if (collectBtn) {
            collectBtn.onclick = () => this.handleCollect(creation.id);
        }
        
        likeBtn?.setAttribute('aria-pressed', String(Boolean(creation.is_liked || creation.liked)));
        collectBtn?.classList.toggle('active', Boolean(creation.is_collected));
        collectBtn?.setAttribute('aria-pressed', String(Boolean(creation.is_collected)));
        document.getElementById('workTitle').textContent = creation.title || '未命名作品';
        const description = document.getElementById('workDescription');
        description.textContent = creation.type === 'article' ? '' : (creation.description || '');
        description.classList.remove('expanded');
        const expand = document.getElementById('expandDescription');
        expand.hidden = description.scrollHeight <= description.clientHeight + 1;
        expand.textContent = '展开说明';
        expand.setAttribute('aria-expanded', 'false');
        document.getElementById('workDate').textContent = creation.published_at || creation.created_at ? this.formatDate(creation.published_at || creation.created_at) : '';
        document.getElementById('workViews').textContent = `${creation.view_count || 0} 次浏览`;
        document.getElementById('workTags').innerHTML = (creation.tags || []).map(tag => `<span># ${this.escapeText(String(typeof tag === 'string' ? tag : tag.name).replace(/^#+\s*/, ''))}</span>`).join('');
        document.querySelector('.work-stage').dataset.type = creation.type;
        document.querySelectorAll('.work-stepper button').forEach(button => { button.disabled = this.creations.length < 2; });
        this.syncFavoriteState(creation);
    }

    async syncFavoriteState(creation) {
        if (!this.isAuthenticated || creation.is_collected !== undefined) return;
        const revision = creation.favoriteRevision || 0;
        try {
            const response = await fetch(`/api/creation-favorites/check/?creation_id=${creation.id}`);
            if (!response.ok) return;
            const result = await response.json();
            if (revision !== (creation.favoriteRevision || 0)) return;
            creation.is_collected = Boolean(result.favorited);
            if (this.creations[this.currentVideoIndex]?.id === creation.id) {
                const button = document.querySelector('.collect-btn');
                button?.classList.toggle('active', creation.is_collected);
                button?.setAttribute('aria-pressed', String(creation.is_collected));
            }
        } catch (error) {
            console.warn('获取收藏状态失败:', error);
        }
    }
    
    async handleFollow(userId) {
        // 处理关注功能
        try {
            // 检查用户是否登录
            const isLoggedIn = await window.checkLoginStatus();
            if (!isLoggedIn) {
                this.showLoginPrompt('关注用户');
                return;
            }
            
            // 检查是否是自己
            const currentUser = this.currentUser;
            const currentUserId = currentUser ? (currentUser.id || currentUser.userId) : null;
            if (currentUserId && currentUserId === userId) {
                this.showError('不能关注自己');
                return;
            }
            
            const csrfToken = await this.getCSRFToken();
            const response = await fetch(`/api/forum/users/${userId}/follow/`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': csrfToken
                }
            });
            
            if (response.ok) {
                const result = await response.json();
                this.showSuccess(result.is_following ? '关注成功' : '取消关注成功');
                
                // 更新关注按钮
                const followBtn = document.getElementById('followBtn');
                if (followBtn) {
                    followBtn.textContent = result.is_following ? '已关注' : '+ 关注';
                }
                
                // 更新创作列表中的is_followed字段
                this.creations.forEach(creation => {
                    if (creation.user && (creation.user.id === userId || creation.user.userId === userId)) {
                        creation.user.is_followed = result.is_following;
                    }
                });
            } else {
                const errorText = await response.text();
                console.error('关注失败响应:', errorText);
                this.showError('关注操作失败，请稍后重试');
            }
        } catch (error) {
            console.error('关注操作失败:', error);
            this.showError('关注操作失败，请稍后重试');
        }
    }
    
    async handleCollect(creationId) {
        // 处理收藏功能
        try {
            // 检查用户是否登录
            const isLoggedIn = await window.checkLoginStatus();
            if (!isLoggedIn) {
                this.showLoginPrompt('收藏创作');
                return;
            }
            
            const creation = this.creations.find(item => item.id === creationId);
            if (creation) creation.favoriteRevision = (creation.favoriteRevision || 0) + 1;
            const csrfToken = await this.getCSRFToken();
            const response = await fetch(`/api/creation-favorites/toggle/`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': csrfToken
                },
                body: JSON.stringify({ creation_id: creationId })
            });
            
            if (response.ok) {
                const result = await response.json();
                if (creation) creation.is_collected = Boolean(result.favorited);
                if (this.creations[this.currentVideoIndex]?.id === creationId) this.updateInteractiveBar(this.currentVideoIndex);
                this.showSuccess(result.message || (result.favorited ? '收藏成功' : '取消收藏成功'));
            } else {
                const errorText = await response.text();
                console.error('收藏失败响应:', errorText);
                this.showError('收藏操作失败，请稍后重试');
            }
        } catch (error) {
            console.error('收藏操作失败:', error);
            this.showError('收藏操作失败，请稍后重试');
        }
    }
    
    startMedia(mediaEl) {
        // 开始媒体加载或播放
        const video = mediaEl.querySelector('video');
        const audio = mediaEl.querySelector('audio');
        const img = mediaEl.querySelector('img[data-src]');
        
        // 加载图片
        if (img) {
            img.src = img.dataset.src;
            img.removeAttribute('data-src');
        }
        
        // 播放视频
        if (video && video.paused) {
            // 可以根据需求决定是否自动播放
            // video.play().catch(err => console.error('自动播放失败:', err));
        }
        
        // 播放音频
        if (audio && audio.paused) {
            // 音频一般不自动播放
        }
    }
    
    stopMedia(mediaEl) {
        // 停止媒体加载或播放
        const video = mediaEl.querySelector('video');
        const audio = mediaEl.querySelector('audio');
        
        // 暂停视频
        if (video && !video.paused) {
            video.pause();
        }
        
        // 暂停音频
        if (audio && !audio.paused) {
            audio.pause();
        }
        
        // 对于未加载的图片，可以停止加载
        // 但对于已加载的图片，我们不做处理
    }
    
    // 清理资源
    cleanup() {
        this.commentsRequestId = (this.commentsRequestId || 0) + 1;
        this.closeCommentsPanel?.({ restoreFocus: false });
        this.navigationObserver?.disconnect();
        if (this.statsUpdateInterval) {
            clearInterval(this.statsUpdateInterval);
        }
        
        if (this.tagsUpdateInterval) {
            clearInterval(this.tagsUpdateInterval);
        }
        
        if (this.observer) {
            this.observer.disconnect();
        }
    }

    refreshCreations() {
        this.currentPage = 1;
        this.loadCreations();
    }

    showLoadingSkeleton() {
        this.closeCommentsPanel?.({ restoreFocus: false });
        this.commentsRequestId = (this.commentsRequestId || 0) + 1;
        this.stopPlayback();
        const tagFilter = document.getElementById('clearTagFilter');
        tagFilter.hidden = !this.currentTag;
        tagFilter.textContent = this.currentTag ? `# ${this.currentTag} ×` : '';
        const container = document.getElementById('creationList');
        container.setAttribute('aria-busy', 'true');
        container.innerHTML = '<div class="creation-loading" role="status"><div class="loading-frame"></div><div class="loading-copy"><span></span><span></span></div><p><i class="fas fa-circle-notch fa-spin" aria-hidden="true"></i> 正在加载作品…</p></div>';
    }

    hideLoadingSkeleton() {
        // 骨架屏会在renderCreations中被替换
    }

    showLoginRequired() {
        // 只显示登录提示模态框，不清空容器
        if (typeof LoginModal !== 'undefined') {
            LoginModal.show({
                title: '请先登录',
                message: '登录后即可发布创作和访问创作者中心',
                action: '发布创作',
                autoRedirect: true
            });
        } else {
            // 降级方案：显示简单的提示
            const container = document.getElementById('creationList');
            if (container) {
                // 创建一个浮动的登录提示
                const loginPrompt = document.createElement('div');
                loginPrompt.className = 'login-prompt';
                loginPrompt.style.cssText = `
                    position: fixed;
                    top: 20px;
                    right: 20px;
                    background: var(--shaanxi-red);
                    color: white;
                    padding: 12px 20px;
                    border-radius: 6px;
                    z-index: 1000;
                    box-shadow: 0 4px 12px rgba(0,0,0,0.15);
                    display: flex;
                    align-items: center;
                    gap: 10px;
                `;
                loginPrompt.innerHTML = `
                    <i class="fas fa-user-lock"></i>
                    <span>登录后即可发布创作</span>
                    <button onclick="window.location.href='/pages/login.html'" style="
                        background: white;
                        color: var(--shaanxi-red);
                        border: none;
                        padding: 4px 12px;
                        border-radius: 4px;
                        cursor: pointer;
                        font-weight: 500;
                    ">去登录</button>
                `;
                document.body.appendChild(loginPrompt);
                
                // 3秒后自动消失
                setTimeout(() => {
                    if (loginPrompt.parentNode) {
                        loginPrompt.parentNode.removeChild(loginPrompt);
                    }
                }, 3000);
            }
        }
    }

    showLoginPrompt(action) {
        if (typeof LoginModal !== 'undefined') {
            LoginModal.show({
                title: '请先登录',
                message: `登录后即可${action}`,
                action: action,
                autoRedirect: true
            });
        } else {
            // 降级方案：创建登录提示模态框
            const modal = document.createElement('div');
            modal.className = 'login-prompt-modal';
            modal.style.cssText = `
                position: fixed;
                top: 0;
                left: 0;
                width: 100%;
                height: 100%;
                background: rgba(0,0,0,0.5);
                display: flex;
                align-items: center;
                justify-content: center;
                z-index: 1000;
            `;
            
            modal.innerHTML = `
                <div class="login-prompt-content" style="
                    background: white;
                    padding: 30px;
                    border-radius: 15px;
                    text-align: center;
                    max-width: 400px;
                    width: 90%;
                    box-shadow: 0 10px 30px rgba(0,0,0,0.3);
                ">
                    <div class="prompt-icon" style="
                        font-size: 3rem;
                        color: #667eea;
                        margin-bottom: 20px;
                    ">
                        <i class="fas fa-user-lock"></i>
                    </div>
                    <h3 style="margin-bottom: 10px; color: #333;">请先登录</h3>
                    <p style="color: #666; margin-bottom: 25px;">登录后即可${action}</p>
                    <div class="prompt-actions" style="display: flex; gap: 15px; justify-content: center;">
                        <button class="prompt-login-btn" style="
                            padding: 12px 25px;
                            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
                            color: white;
                            border: none;
                            border-radius: 8px;
                            cursor: pointer;
                            font-weight: 600;
                        ">
                            <i class="fas fa-sign-in-alt"></i>
                            立即登录
                        </button>
                        <button class="prompt-cancel-btn" style="
                            padding: 12px 25px;
                            background: #f8f9fa;
                            color: #666;
                            border: 1px solid #ddd;
                            border-radius: 8px;
                            cursor: pointer;
                            font-weight: 600;
                        ">
                            取消
                        </button>
                    </div>
                </div>
            `;
            
            // 添加事件监听器
            modal.querySelector('.prompt-login-btn').addEventListener('click', () => {
                window.location.href = '/pages/login.html';
            });
            
            modal.querySelector('.prompt-cancel-btn').addEventListener('click', () => {
                document.body.removeChild(modal);
            });
            
            // 点击模态框外部关闭
            modal.addEventListener('click', (e) => {
                if (e.target === modal) {
                    document.body.removeChild(modal);
                }
            });
            
            document.body.appendChild(modal);
        }
    }

    showError(message) {
        if (typeof NotificationManager !== 'undefined') {
            NotificationManager.error(message);
        } else {
            alert(message);
        }
    }

    showSuccess(message) {
        if (typeof NotificationManager !== 'undefined') {
            NotificationManager.success(message, { key: 'creation-feedback', duration: 2400 });
        } else {
            alert(message);
        }
    }

    showInfo(message) {
        if (typeof NotificationManager !== 'undefined') {
            NotificationManager.info(message, { key: 'creation-feedback', duration: 2400 });
        } else {
            alert(message);
        }
    }

    getTypeLabel(type) {
        const labels = {
            'video': '视频',
            'photo': '图片',
            'article': '文章',
            'music': '音乐'
        };
        return labels[type] || '创作';
    }

    formatDate(dateString) {
        const date = new Date(dateString);
        const now = new Date();
        const diff = now - date;
        
        const minute = 60 * 1000;
        const hour = 60 * minute;
        const day = 24 * hour;
        
        if (diff < hour) {
            return Math.floor(diff / minute) + '分钟前';
        } else if (diff < day) {
            return Math.floor(diff / hour) + '小时前';
        } else if (diff < 7 * day) {
            return Math.floor(diff / day) + '天前';
        } else {
            return date.toLocaleDateString('zh-CN');
        }
    }

    async getCSRFToken() {
        // 首先尝试从DOM获取CSRF token
        const domToken = document.querySelector('[name=csrfmiddlewaretoken]')?.value;
        if (domToken) {
            return domToken;
        }
        
        // 如果DOM中没有，通过API获取CSRF token
        try {
            const response = await fetch('/api/auth/csrf/');
            if (response.ok) {
                const data = await response.json();
                return data.csrfToken || '';
            }
        } catch (error) {
            console.error('获取CSRF token失败:', error);
        }
        
        return '';
    }
}

// 全局实例
let userCreation;

// 页面加载完成后初始化
document.addEventListener('DOMContentLoaded', () => {
    userCreation = new UserCreation();
});
