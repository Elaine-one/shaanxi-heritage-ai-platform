const escapeHtml = (value) => Sanitizer.escapeText(value);
const safeExternalUrl = (value) => Sanitizer.sanitizeExternalURL(value);

// 列表可借用关联项目封面。正文只展示资讯本身的照片及署名。
function newsArtwork(news, slot) {
    const cover = Sanitizer.sanitizeMediaURL(news.image_url);
    const project = !cover && news.illustration;
    const image = cover || (project && Sanitizer.sanitizeMediaURL(project.url));
    if (!image && slot === 'card') return '';
    const fallback = slot === 'card' ? '' : `/static/images/news/${slot}-placeholder.jpg`;
    const caption = image && project
        ? `<span class="news-illustration">配图 · ${escapeHtml(project.project)}</span>` : '';
    const markup = `<img src="${image || fallback}" alt="" ${slot === 'hero' ? 'class="hero-image"' : 'loading="lazy"'}
        data-fallback="${fallback}">${caption}`;
    return slot === 'card' ? `<div class="news-card-image">${markup}</div>` : markup;
}

class NewsPage {
    constructor() {
        this.currentPage = 1;
        this.pageSize = 12;
        this.isLoading = false;
        this.hasMore = true;
        this.viewCounts = new Map();
        this.pendingDetailIds = new Set();
        this.detailVersion = 0;
        this.activeDetailId = null;
        this.modalShowTimer = null;
        this.modalCloseTimer = null;
        this.listVersion = 0;
        this.listFailed = false;
        this.heroIndex = 0;
        this.heroData = [];
        this.featuredData = [];
        this.heroTimer = null;
        this.currentFilters = {
            search: '',
            source: '',
            tag: '',
            ordering: '-publish_date'
        };
        
        this.init();
    }
    
    init() {
        this.bindEvents();
        this.loadHeroNews();
        this.loadFeaturedNews();
        this.loadNews();
        const id = Number(new URLSearchParams(location.search).get('id'));
        if (Number.isSafeInteger(id) && id > 0) this.showNewsDetail({ id });
    }
    
    bindEvents() {
        document.getElementById('closeModal').addEventListener('click', () => {
            this.closeModal();
        });
        
        document.getElementById('newsModal').addEventListener('click', (e) => {
            if (e.target.id === 'newsModal') {
                this.closeModal();
            }
        });
        
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') {
                this.closeModal();
            }
        });
        
        document.getElementById('loadMoreBtn').addEventListener('click', () => {
            this.loadMore();
        });
        
        const search = document.getElementById('newsSearch');
        search.onsubmit = event => {
            event.preventDefault();
            this.currentFilters.search = search.elements.search.value.trim();
            this.resetAndLoad();
        };
        search.onreset = () => {
            this.currentFilters.search = '';
            this.resetAndLoad();
        };

        document.querySelector('.hero-prev').addEventListener('click', () => {
            this.prevHero();
        });
        
        document.querySelector('.hero-next').addEventListener('click', () => {
            this.nextHero();
        });
        document.getElementById('heroCarousel').addEventListener('click', event => {
            const link = event.target.closest('.hero-btn');
            if (!link) return;
            event.preventDefault();
            const news = this.heroData.find(item => item.id === Number(link.dataset.newsId));
            if (news) this.showNewsDetail(news);
        });
    }
    
    async loadHeroNews() {
        try {
            const response = await fetch('/api/news/?page=1&page_size=5&ordering=-view_count', { cache: 'no-store' });
            const data = await response.json();
            
            if (!response.ok || !Array.isArray(data?.results)) throw new Error('头条资讯不可用');
            const heroResults = data.results;
            if (heroResults.length > 0) {
                this.heroData = heroResults.map(news => this.applyKnownViewCount(news));
                this.renderHero();
            } else {
                this.heroData = [];
                const carousel = document.getElementById('heroCarousel');
                if (carousel) carousel.innerHTML = '<div class="hero-empty" role="status">暂无非遗资讯</div>';
                const indicators = document.getElementById('heroIndicators');
                if (indicators) indicators.innerHTML = '';
            }
        } catch (error) {
            console.error('加载头条资讯失败:', error);
            document.getElementById('heroCarousel').innerHTML = '<div class="hero-empty" role="status">头条资讯暂时无法加载</div>';
        }
    }
    
    renderHero() {
        if (this.heroData.length === 0) return;
        
        const carousel = document.getElementById('heroCarousel');
        const indicators = document.getElementById('heroIndicators');
        
        carousel.innerHTML = this.heroData.map((news, index) => `
            <div class="hero-slide ${index === 0 ? 'active' : ''}" data-index="${index}" ${index ? 'inert' : ''}>
                ${newsArtwork(news, 'hero')}
                <div class="hero-overlay"></div>
                <div class="hero-content">
                    <span class="hero-badge">${escapeHtml(news.source || '非遗资讯')}</span>
                    <h2 class="hero-title">${escapeHtml(news.title)}</h2>
                    <p class="hero-summary">${escapeHtml(news.summary || '点击查看详情...')}</p>
                    <a href="#" class="hero-btn" data-news-id="${news.id}">
                        <i class="fas fa-book-open"></i>
                        阅读全文
                    </a>
                </div>
            </div>
        `).join('');
        
        if (this.heroData.length < 2) return;
        document.querySelectorAll('.hero-nav').forEach(button => { button.hidden = false; });
        indicators.innerHTML = this.heroData.map((_, index) => `
            <button type="button" aria-label="第 ${index + 1} 条资讯" class="hero-indicator ${index === 0 ? 'active' : ''}" data-index="${index}"></button>
        `).join('');
        
        indicators.querySelectorAll('.hero-indicator').forEach(indicator => {
            indicator.addEventListener('click', (e) => {
                const index = parseInt(e.target.dataset.index);
                this.goToHero(index);
            });
        });
        
        this.startHeroAutoPlay();
    }
    
    startHeroAutoPlay() {
        if (this.heroTimer) {
            clearInterval(this.heroTimer);
        }
        
        this.heroTimer = setInterval(() => {
            if (!document.querySelector('.hero-section:focus-within')) this.nextHero();
        }, 5000);
    }
    
    prevHero() {
        this.heroIndex = (this.heroIndex - 1 + this.heroData.length) % this.heroData.length;
        this.updateHero();
    }
    
    nextHero() {
        this.heroIndex = (this.heroIndex + 1) % this.heroData.length;
        this.updateHero();
    }
    
    goToHero(index) {
        this.heroIndex = index;
        this.updateHero();
    }
    
    updateHero() {
        const slides = document.querySelectorAll('.hero-slide');
        const indicators = document.querySelectorAll('.hero-indicator');
        
        slides.forEach((slide, index) => {
            slide.classList.toggle('active', index === this.heroIndex);
            slide.inert = index !== this.heroIndex;
        });
        
        indicators.forEach((indicator, index) => {
            indicator.classList.toggle('active', index === this.heroIndex);
        });
        
        this.startHeroAutoPlay();
    }
    
    async loadFeaturedNews() {
        try {
            const response = await fetch('/api/news/?page=1&page_size=3&is_featured=true&ordering=-publish_date', { cache: 'no-store' });
            const data = await response.json();
            
            if (data.results && data.results.length > 0) {
                this.renderFeatured(data.results);
            } else {
                document.querySelector('.featured-section').hidden = true;
            }
        } catch (error) {
            console.error('加载精选资讯失败:', error);
            document.querySelector('.featured-section').hidden = true;
        }
    }
    
    renderFeatured(newsList) {
        this.featuredData = newsList;
        newsList.forEach(news => this.applyKnownViewCount(news));
        const grid = document.getElementById('featuredGrid');
        
        grid.innerHTML = newsList.map(news => {
            const category = this.getNewsCategory(news);
            const publishDate = news.publish_date_formatted || new Date(news.publish_date).toLocaleDateString('zh-CN');
            
            return `
                <div class="featured-card" data-id="${news.id}">
                    <div class="featured-card-image">
                        ${newsArtwork(news, 'featured')}
                        <span class="featured-card-category ${category}">${this.getCategoryLabel(category)}</span>
                    </div>
                    <div class="featured-card-content">
                        <h3 class="featured-card-title">${escapeHtml(news.title)}</h3>
                        <p class="featured-card-summary">${escapeHtml(news.summary || '暂无摘要')}</p>
                        <div class="featured-card-meta">
                            <span><i class="fas fa-calendar"></i> ${publishDate}</span>
                            <span data-view-count><i class="fas fa-eye"></i> ${news.view_count || 0}</span>
                        </div>
                    </div>
                </div>
            `;
        }).join('');
        
        grid.querySelectorAll('.featured-card').forEach(card => {
            card.addEventListener('click', () => {
                const newsId = parseInt(card.dataset.id);
                const news = newsList.find(n => n.id === newsId);
                if (news) {
                    this.showNewsDetail(news);
                }
            });
        });
    }
    
    getNewsCategory(news) {
        return ['craft', 'folk', 'story', 'policy'].includes(news.category) ? news.category : 'news';
    }
    
    getCategoryLabel(category) {
        const labels = {
            'craft': '传统技艺',
            'folk': '民俗活动',
            'story': '传承故事',
            'policy': '政策动态'
        };
        return labels[category] || '资讯';
    }
    
    resetAndLoad() {
        this.currentPage = 1;
        this.hasMore = true;
        this.listVersion++;
        this.isLoading = false;
        this.loadNews();
    }
    
    async loadNews() {
        if (this.isLoading || !this.hasMore) return;
        
        const version = this.listVersion;
        this.listFailed = false;
        this.isLoading = true;
        this.showLoading();
        
        try {
            const params = new URLSearchParams({
                page: this.currentPage,
                page_size: this.pageSize,
                ...this.currentFilters
            });
            
            
            for (const [key, value] of [...params.entries()]) {
                if (!value) {
                    params.delete(key);
                }
            }
            
            const response = await fetch(`/api/news/?${params}`, { cache: 'no-store' });
            const data = await response.json();
            
            if (version !== this.listVersion) return;
            if (response.ok === false || !Array.isArray(data?.results)) {
                this.showError('加载资讯失败');
                return;
            }
            this.renderNews(data.results);
            this.hasMore = !!data.next;
            this.updateLoadMoreButton();
        } catch (error) {
            if (version !== this.listVersion) return;
            console.error('加载资讯失败:', error);
            this.showError('网络错误，请稍后重试');
        } finally {
            if (version === this.listVersion) {
                this.isLoading = false;
                this.hideLoading();
            }
        }
    }
    
    
    renderNews(newsList) {
        const newsGrid = document.getElementById('newsGrid');
        
        if (this.currentPage === 1 && newsList.length === 0) {
            this.showEmptyState();
            return;
        }
        
        // 一次替换整页，加载更多只追加，避免中间加载行改变列表高度。
        const fragment = document.createDocumentFragment();
        for (const row of newsList) fragment.appendChild(this.createNewsCard(row));
        if (this.currentPage === 1) newsGrid.replaceChildren(fragment);
        else newsGrid.appendChild(fragment);
    }

    createNewsCard(news) {
        this.applyKnownViewCount(news);
        const card = document.createElement('div');
        card.className = 'news-card';
        card.dataset.id = news.id;
        
        const category = this.getNewsCategory(news);
        card.dataset.category = category;
        
        card.addEventListener('click', () => this.showNewsDetail(news));
        
        const publishDate = news.publish_date_formatted || new Date(news.publish_date).toLocaleDateString('zh-CN');
        const tags = news.tags ? news.tags.split(',').map(tag => tag.trim()).filter(tag => tag) : [];
        
        card.innerHTML = `
            ${newsArtwork(news, 'card')}
            <div class="news-card-content">
                <div class="news-card-source">${escapeHtml(news.source || this.getCategoryLabel(category))}</div>
                <h3 class="news-card-title">${escapeHtml(news.title)}</h3>
                <p class="news-card-summary">${escapeHtml(news.summary || '暂无摘要')}</p>
                ${tags.length > 0 ? `
                    <div class="news-card-tags">
                        ${tags.slice(0, 3).map(tag => `<span class="news-tag">${escapeHtml(tag)}</span>`).join('')}
                    </div>
                ` : ''}
                <div class="news-card-footer">
                    <span><i class="fas fa-calendar"></i> ${publishDate}</span>
                    <span class="news-views" data-view-count><i class="fas fa-eye"></i> ${news.view_count || 0}</span>
                </div>
            </div>
        `;
        
        return card;
    }
    
    applyKnownViewCount(news) {
        const count = Math.max(news.view_count || 0, this.viewCounts.get(news.id) || 0);
        news.view_count = count;
        this.viewCounts.set(news.id, count);
        return news;
    }

    syncViewCount(news) {
        this.applyKnownViewCount(news);
        if (this.activeDetailId === news.id) {
            document.getElementById('modalViews').textContent = news.view_count;
        }
        [...this.heroData, ...this.featuredData].forEach(entry => {
            if (entry.id === news.id) entry.view_count = news.view_count;
        });
        document.querySelectorAll(`.news-card[data-id="${news.id}"], .featured-card[data-id="${news.id}"]`).forEach(card => {
            const views = card.querySelector('[data-view-count]');
            if (views) views.innerHTML = `<i class="fas fa-eye"></i> ${news.view_count}`;
        });
    }

    async showNewsDetail(news) {
        if (this.pendingDetailIds.has(news.id) || this.activeDetailId === news.id) return;
        const version = ++this.detailVersion;
        this.pendingDetailIds.add(news.id);
        try {
            const response = await fetch(`/api/news/${news.id}/`, { cache: 'no-store' });
            if (!response.ok || !response.headers.get('content-type')?.includes('application/json')) {
                throw new Error('详情接口返回异常');
            }
            const updated = await response.json();
            if (updated.id !== news.id || !Number.isInteger(updated.view_count) || updated.view_count < 0) {
                throw new Error('详情接口计数无效');
            }
            // 详情接口已为纯读：先以详情返回值同步显示（关闭态卡片也更新），
            // POST view/ 的最新计数返回后覆盖；失败保持详情值，且不阻塞弹窗。
            this.syncViewCount(updated);
            news.view_count = updated.view_count;
            window.API.recordContentView(`/api/news/${news.id}/view/`).then(freshCount => {
                if (freshCount !== null) {
                    updated.view_count = freshCount;
                    news.view_count = updated.view_count;
                    this.syncViewCount(updated);
                }
            });
            // 已关闭或切换的请求仍同步计数，但不能重新打开或覆盖弹窗。
            if (version !== this.detailVersion) return;
            this.populateModal(updated);
            this.activeDetailId = news.id;
            const modal = document.getElementById('newsModal');
            clearTimeout(this.modalCloseTimer);
            clearTimeout(this.modalShowTimer);
            modal.style.display = 'block';
            document.body.style.overflow = 'hidden';
            this.modalShowTimer = setTimeout(() => {
                if (version === this.detailVersion) modal.classList.add('visible');
            }, 10);
        } catch (error) {
            console.error('加载资讯详情失败:', error);
            if (version === this.detailVersion) window.alert('资讯详情加载失败，请稍后重试。');
        } finally {
            this.pendingDetailIds.delete(news.id);
        }
    }

    populateModal(news) {
        const modalTitle = document.getElementById('modalTitle');
        modalTitle.textContent = news.title;
        modalTitle.style.opacity = '0';
        modalTitle.style.transform = 'translateY(-20px)';
        
        setTimeout(() => {
            modalTitle.style.transition = 'opacity 0.5s ease, transform 0.5s ease';
            modalTitle.style.opacity = '1';
            modalTitle.style.transform = 'translateY(0)';
        }, 200);
        
        const author = document.getElementById('modalAuthor');
        author.textContent = news.author || (news.original_publisher && news.original_publisher !== news.source ? '原发单位　' + news.original_publisher : '');
        author.parentElement.hidden = !author.textContent;
        const related = document.getElementById('relatedProjects');
        related.hidden = !news.related_projects?.length;
        related.innerHTML = related.hidden ? '' : '<h3>相关非遗项目</h3>' +
            news.related_projects.map(project =>
                `<a href="heritage-detail.html?id=${encodeURIComponent(project.id)}">${escapeHtml(project.name)}</a>`
            ).join('');
        document.getElementById('modalDate').textContent = news.publish_date_formatted || new Date(news.publish_date).toLocaleDateString('zh-CN');
        document.getElementById('modalSource').textContent = news.source || '未知来源';
        document.getElementById('modalViews').textContent = news.view_count || 0;
        
        const imageContainer = document.getElementById('modalImageContainer');
        const image = document.getElementById('modalImage');
        const caption = document.getElementById('modalImageCredit');
        const credit = news.cover_credit || {};
        const source = safeExternalUrl(credit.source_url);
        caption.innerHTML = [
            escapeHtml(credit.credit_line || credit.creator),
            source && `<a href="${escapeHtml(source)}" target="_blank" rel="noopener noreferrer">图片出处</a>`,
            escapeHtml(credit.modification)
        ].filter(Boolean).join(' · ');
        caption.hidden = !caption.innerHTML;
        if (news.image_url) {
            image.src = news.image_url;
            image.alt = news.title;
            imageContainer.style.display = 'block';
        } else {
            image.removeAttribute('src');
            imageContainer.style.display = 'none';
        }
        
        const summaryElement = document.getElementById('modalSummary');
        if (news.summary) {
            summaryElement.textContent = news.summary;
            summaryElement.style.display = 'block';
        } else {
            summaryElement.style.display = 'none';
        }
        
        const contentElement = document.getElementById('modalContent');
        contentElement.innerHTML = this.formatContent(news.content);
        contentElement.style.opacity = '0';
        
        setTimeout(() => {
            contentElement.style.transition = 'opacity 0.5s ease';
            contentElement.style.opacity = '1';
        }, 400);
        
        const tagsContainer = document.getElementById('modalTags');
        if (news.tags) {
            const tags = news.tags.split(',').map(tag => tag.trim()).filter(tag => tag);
            tagsContainer.innerHTML = tags.map(tag => `<span class="news-tag">${escapeHtml(tag)}</span>`).join('');
            tagsContainer.style.display = 'flex';
        } else {
            tagsContainer.style.display = 'none';
        }
        
        const sourceLink = document.getElementById('modalSourceLink');
        const safeSourceUrl = safeExternalUrl(news.source_url);
        if (safeSourceUrl) {
            sourceLink.href = safeSourceUrl;
            sourceLink.style.display = 'inline-flex';
        } else {
            sourceLink.style.display = 'none';
        }
    }
    
    formatContent(content) {
        if (!content) return '暂无详细内容';
        
        return escapeHtml(content)
            .replace(/\n\n/g, '</p><p>')
            .replace(/\n/g, '<br>')
            .replace(/^/, '<p>')
            .replace(/$/, '</p>');
    }
    
    closeModal() {
        ++this.detailVersion;
        this.activeDetailId = null;
        clearTimeout(this.modalShowTimer);
        clearTimeout(this.modalCloseTimer);
        const modal = document.getElementById('newsModal');
        modal.classList.remove('visible');
        this.modalCloseTimer = setTimeout(() => {
            modal.style.display = 'none';
            document.body.style.overflow = 'auto';
        }, 300);
    }

    loadMore() {
        if (this.isLoading || !this.hasMore) return;
        if (!this.listFailed) this.currentPage++;
        return this.loadNews();
    }
    
    updateLoadMoreButton() {
        const loadMoreBtn = document.getElementById('loadMoreBtn');
        if (this.hasMore) {
            loadMoreBtn.style.display = 'inline-flex';
            loadMoreBtn.disabled = false;
        } else {
            loadMoreBtn.style.display = 'none';
        }
    }
    
    showLoading() {
        const grid = document.getElementById('newsGrid');
        grid.setAttribute('aria-busy', 'true');
        if (!grid.childElementCount) {
            grid.innerHTML = '<div class="loading" role="status" style="grid-column: 1 / -1;">加载中…</div>';
        }
        const loadMoreBtn = document.getElementById('loadMoreBtn');
        loadMoreBtn.disabled = true;
        loadMoreBtn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> 加载中...';
    }
    
    hideLoading() {
        document.getElementById('newsGrid').removeAttribute('aria-busy');
        const loadMoreBtn = document.getElementById('loadMoreBtn');
        loadMoreBtn.disabled = false;
        if (this.listFailed) {
            loadMoreBtn.style.display = 'inline-flex';
            loadMoreBtn.textContent = '加载失败，点击重试';
        } else {
            loadMoreBtn.innerHTML = '<i class="fas fa-plus"></i> 加载更多';
        }
    }
    
    showEmptyState() {
        const newsGrid = document.getElementById('newsGrid');
        newsGrid.innerHTML = `
            <div class="empty-state" style="grid-column: 1 / -1;">
                <i class="fas fa-newspaper"></i>
                <h3>暂无资讯</h3>
                <p>未找到符合搜索条件的资讯</p>
            </div>
        `;
        
        document.getElementById('loadMoreBtn').style.display = 'none';
    }
    
    showError(message) {
        this.listFailed = true;
        const newsGrid = document.getElementById('newsGrid');
        if (this.currentPage === 1) {
            newsGrid.innerHTML = `
                <div class="empty-state" style="grid-column: 1 / -1;">
                    <i class="fas fa-exclamation-triangle"></i>
                    <h3>加载失败</h3>
                    <p>${escapeHtml(message)}</p>
                </div>
            `;
        }
    }
}

let newsPage;
document.addEventListener('DOMContentLoaded', () => {
    document.addEventListener('error', event => {
        const image = event.target;
        if (!image.matches?.('img[data-fallback]')) return;
        const caption = image.nextElementSibling;
        if (caption?.matches('.news-illustration')) caption.remove();
        const fallback = image.dataset.fallback;
        if (fallback && image.getAttribute('src') !== fallback) {
            image.src = fallback;
        } else if (image.parentElement.classList.contains('news-card-image')) {
            image.parentElement.hidden = true;
        } else {
            image.hidden = true;
        }
    }, true);
    newsPage = new NewsPage();
});

if (typeof module !== 'undefined' && module.exports) {
    module.exports = NewsPage;
}
