// 相关政策页面JavaScript

const escapeHtml = (value) => Sanitizer.escapeText(value);
const safeExternalUrl = (value) => Sanitizer.sanitizeExternalURL(value);

class PolicyPage {
    constructor() {
        this.currentPage = 1;
        this.pageSize = 12;
        this.isLoading = false;
        this.hasMore = true;
        this.viewCounts = new Map();
        this.pendingDetailIds = new Set();
        this.detailVersion = 0;
        this.activeDetailId = null;
        this.currentFilters = {
            search: '',
            policy_type: '',
            authority: '',
            tag: '',
            ordering: '-publish_date'
        };
        this.searchTimeout = null;
        this.suggestionVersion = 0;
        this.listVersion = 0;
        this.listFailed = false;
        this.init();
    }
    
    init() {
        this.bindEvents();
        this.loadPolicies();
        this.loadFilterOptions();
        const id = Number(new URLSearchParams(location.search).get('id'));
        if (Number.isSafeInteger(id) && id > 0) this.showPolicyDetail({ id });
    }
    
    bindEvents() {
        const searchInput = document.getElementById('searchInput');
        const searchBtn = document.getElementById('searchBtn');
        
        searchBtn.addEventListener('click', () => this.handleSearch());
        searchInput.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') {
                this.handleSearch();
            }
        });
        
        searchInput.addEventListener('input', (e) => {
            this.hideSearchSuggestions();
            const query = e.target.value.trim();
            
            if (query.length >= 2) {
                this.searchTimeout = setTimeout(() => {
                    this.showSearchSuggestions(query);
                }, 300);
            }
        });
        
        searchInput.addEventListener('search', () => {
            if (!searchInput.value && this.currentFilters.search) this.handleSearch();
        });

        document.addEventListener('click', (e) => {
            if (!e.target.closest('.search-box')) {
                this.hideSearchSuggestions();
            }
        });
        
        const filters = {
            typeFilter: 'policy_type',
            authorityFilter: 'authority',
            tagFilter: 'tag',
            sortBy: 'ordering'
        };
        for (const [id, key] of Object.entries(filters)) {
            document.getElementById(id).addEventListener('change', e => {
                this.currentFilters[key] = e.target.value;
                this.resetAndLoad();
            });
        }
        document.getElementById('resetFilters').addEventListener('click', () => {
            searchInput.value = '';
            for (const [id, key] of Object.entries(filters)) {
                const select = document.getElementById(id);
                select.selectedIndex = 0;
                this.currentFilters[key] = select.value;
            }
            window.UnifiedSelect.refresh();
            this.handleSearch();
        });

        document.getElementById('loadMoreBtn').addEventListener('click', () => {
            this.loadMore();
        });
        
        document.getElementById('closeModal').addEventListener('click', () => {
            this.closeModal();
        });
        
        document.getElementById('policyModal').addEventListener('click', (e) => {
            if (e.target.id === 'policyModal') {
                this.closeModal();
            }
        });
        
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') {
                this.hideSearchSuggestions();
                this.closeModal();
            }
        });
    }
    
    handleSearch() {
        const searchInput = document.getElementById('searchInput');
        this.currentFilters.search = searchInput.value.trim();
        this.hideSearchSuggestions();
        this.resetAndLoad();
    }
    
    resetAndLoad() {
        this.currentPage = 1;
        this.hasMore = true;
        this.listVersion++;
        this.isLoading = false;
        this.loadPolicies();
    }

    async loadPolicies() {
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
            
            const response = await fetch(`/api/policies/?${params}`, { cache: 'no-store' });
            const data = await response.json();
            
            if (version !== this.listVersion) return;
            if (response.ok === false || !Array.isArray(data?.results)) {
                this.showError('加载政策失败');
                return;
            }
            document.getElementById('policyCount').textContent = Number.isInteger(data.count) ? `共 ${data.count} 份` : '';
            this.renderPolicies(data.results);
            this.hasMore = !!data.next;
            this.updateLoadMoreButton();
        } catch (error) {
            if (version !== this.listVersion) return;
            console.error('加载政策失败:', error);
            this.showError('网络错误，请稍后重试');
        } finally {
            if (version === this.listVersion) {
                this.isLoading = false;
                this.hideLoading();
            }
        }
    }
    
    async loadFilterOptions() {
        try {
            const typesResponse = await fetch('/api/policies/policy_types/');
            const types = await typesResponse.json();
            this.populateSelect('typeFilter', types, 'policy_type');
            
            const authoritiesResponse = await fetch('/api/policies/issuing_authorities/');
            const authorities = await authoritiesResponse.json();
            this.populateSelect('authorityFilter', authorities, 'issuing_authority');
            
            const tagsResponse = await fetch('/api/policies/tags/');
            const tags = await tagsResponse.json();
            this.populateSelect('tagFilter', tags, 'tag');
        } catch (error) {
            console.error('加载筛选选项失败:', error);
        }
    }
    
    populateSelect(selectId, options, key) {
        const select = document.getElementById(selectId);
        const defaultOption = select.querySelector('option[value=""]');
        
        select.innerHTML = '';
        select.appendChild(defaultOption);
        
        options.forEach(option => {
            const optionElement = document.createElement('option');
            
            if (typeof option === 'object' && option !== null) {
                if (option.value !== undefined && option.label !== undefined) {
                    optionElement.value = option.value;
                    optionElement.textContent = option.label;
                } else if (option[key] !== undefined) {
                    optionElement.value = option[key];
                    optionElement.textContent = option[key];
                } else {
                    console.warn('无效的选项对象:', option);
                    return;
                }
            } else {
                optionElement.value = option;
                optionElement.textContent = option;
            }
            
            select.appendChild(optionElement);
        });
    }
    
    renderPolicies(policiesList) {
        const policyGrid = document.getElementById('policyGrid');
        
        if (this.currentPage === 1 && policiesList.length === 0) {
            this.showEmptyState();
            return;
        }
        
        // 一次替换整页，加载更多只追加，避免中间加载行改变列表高度。
        const fragment = document.createDocumentFragment();
        for (const row of policiesList) fragment.appendChild(this.createPolicyCard(row));
        if (this.currentPage === 1) policyGrid.replaceChildren(fragment);
        else policyGrid.appendChild(fragment);
    }

    createPolicyCard(policy) {
        this.applyKnownViewCount(policy);
        const card = document.createElement('li');
        card.className = 'policy-card';
        card.dataset.id = policy.id;
        card.addEventListener('click', () => this.showPolicyDetail(policy));

        const publishDate = policy.publish_date_formatted || policy.publish_date;
        const effectiveDate = policy.effective_date_formatted || policy.effective_date;
        const meta = [
            policy.issuing_authority,
            policy.policy_number,
            effectiveDate && `${effectiveDate} 生效`
        ].filter(Boolean);
        card.innerHTML = `
            <span class="policy-type-badge" data-type="${escapeHtml(policy.policy_type || '')}">${escapeHtml(policy.policy_type_display || '其他')}</span>
            <h2><button type="button" class="policy-card-title" aria-haspopup="dialog">${escapeHtml(policy.title)}</button></h2>
            <div class="policy-card-meta">
                ${meta.map(value => `<span>${escapeHtml(value)}</span>`).join('')}
                <span class="policy-views" data-view-count><i class="fas fa-eye"></i> ${policy.view_count}</span>
            </div>
            <span class="publish-date">${publishDate ? `${escapeHtml(publishDate)} 发布` : ''}</span>
        `;
        return card;
    }

    applyKnownViewCount(policy) {
        const count = Math.max(policy.view_count || 0, this.viewCounts.get(policy.id) || 0);
        policy.view_count = count;
        this.viewCounts.set(policy.id, count);
        return policy;
    }

    syncViewCount(policy) {
        this.applyKnownViewCount(policy);
        if (this.activeDetailId === policy.id) {
            document.getElementById('modalViews').textContent = policy.view_count;
        }
        document.querySelectorAll(`.policy-card[data-id="${policy.id}"]`).forEach(card => {
            const views = card.querySelector('[data-view-count]');
            if (views) views.innerHTML = `<i class="fas fa-eye"></i> ${policy.view_count}`;
        });
    }

    async showPolicyDetail(policy) {
        if (this.pendingDetailIds.has(policy.id) || this.activeDetailId === policy.id) return;
        const version = ++this.detailVersion;
        this.pendingDetailIds.add(policy.id);
        try {
            const response = await fetch(`/api/policies/${policy.id}/`, { cache: 'no-store' });
            if (!response.ok || !response.headers.get('content-type')?.includes('application/json')) {
                throw new Error('详情接口返回异常');
            }
            const updated = await response.json();
            if (updated.id !== policy.id || !Number.isInteger(updated.view_count) || updated.view_count < 0) {
                throw new Error('详情接口计数无效');
            }
            // 详情接口已为纯读：先以详情返回值同步显示（关闭态卡片也更新），
            // POST view/ 的最新计数返回后覆盖；失败保持详情值，且不阻塞弹窗。
            this.syncViewCount(updated);
            policy.view_count = updated.view_count;
            window.API.recordContentView(`/api/policies/${policy.id}/view/`).then(freshCount => {
                if (freshCount !== null) {
                    updated.view_count = freshCount;
                    policy.view_count = updated.view_count;
                    this.syncViewCount(updated);
                }
            });
            // 已关闭或切换的请求仍同步计数，但不能重新打开或覆盖弹窗。
            if (version !== this.detailVersion) return;
            this.populateModal(updated);
            this.activeDetailId = policy.id;
            const modal = document.getElementById('policyModal');
            modal.showModal();
            modal.querySelector('.modal-body').scrollTop = 0;
        } catch (error) {
            console.error('加载政策详情失败:', error);
            if (version === this.detailVersion) window.alert('政策详情加载失败，请稍后重试。');
        } finally {
            this.pendingDetailIds.delete(policy.id);
        }
    }

    populateModal(policy) {
        document.getElementById('modalTitle').textContent = policy.title;
        document.getElementById('modalPolicyType').textContent = policy.kind_raw || policy.policy_type_display || '其他';
        document.getElementById('modalViews').textContent = policy.view_count;

        const effectiveDate = policy.effective_date_formatted || policy.effective_date;
        const publishDate = policy.publish_date_formatted || policy.publish_date;
        // 数据源同时记录文件用途和效力，仅展示明确的效力结论及其时间范围。
        const evidence = policy.legal_status_evidence;
        const status = evidence?.status?.replace('有效(发布机关页面标注)', '有效');
        const metadata = [
            policy.issuing_authority,
            policy.policy_number,
            publishDate && `${publishDate} 发布`,
            effectiveDate && `${effectiveDate} 生效`,
            policy.adopted_on && `${policy.adopted_on} 通过`,
            policy.approved_by && `批准机关：${policy.approved_by}`,
            policy.approved_on && `${policy.approved_on} 批准`,
            policy.signed_on && `${policy.signed_on} 签署`,
            ['有效', '现行有效', '失效', '废止', '已废止', '尚未生效'].includes(status)
                && `${status}${evidence.as_of ? '（截至' + evidence.as_of + '）' : ''}`
        ].filter(Boolean);
        document.getElementById('policyMeta').innerHTML = metadata.map(value => `<span>${escapeHtml(value)}</span>`).join('');
        document.getElementById('modalSummary').textContent = policy.summary || '';
        document.getElementById('modalContent').innerHTML = this.formatContent(policy);
        document.getElementById('modalTags').textContent = policy.tags || '';

        const sourceLink = document.getElementById('modalSourceLink');
        const safeSourceUrl = safeExternalUrl(policy.source_url);
        if (safeSourceUrl) {
            sourceLink.href = safeSourceUrl;
            sourceLink.style.display = 'inline-flex';
        } else {
            sourceLink.style.display = 'none';
        }
        
        const files = document.getElementById('policyFiles');
        files.replaceChildren();
        const attachments = policy.attachments?.length ? policy.attachments :
            (policy.attachment_url ? [{ url: policy.attachment_url, title: '下载附件' }] : []);
        for (const attachment of attachments) {
            const url = attachment.url;
            if (!url || !(url.startsWith('/media/') || safeExternalUrl(url))) continue;
            const link = document.createElement('a');
            link.href = url;
            link.className = 'attachment-link';
            link.textContent = attachment.title || '下载附件';
            link.download = attachment.title || '';
            link.rel = 'noopener noreferrer';
            files.appendChild(link);
        }
    }
    
    formatContent(policy) {
        const lines = (policy.content || '').split(/\r?\n/).map(line => line.trim()).filter(Boolean);
        // 只跳过开头已在页眉呈现的题名、文号，正文中的同名引用仍需保留。
        if (policy.title && lines[0] === policy.title) lines.shift();
        if (policy.policy_number && lines[0] === policy.policy_number) lines.shift();
        return lines.map(line => `<p>${escapeHtml(line)}</p>`).join('');
    }

    closeModal() {
        ++this.detailVersion;
        this.activeDetailId = null;
        document.getElementById('policyModal').close();
    }

    loadMore() {
        if (this.isLoading || !this.hasMore) return;
        if (!this.listFailed) this.currentPage++;
        return this.loadPolicies();
    }
    
    updateLoadMoreButton() {
        const loadMoreBtn = document.getElementById('loadMoreBtn');
        if (this.hasMore) {
            loadMoreBtn.style.display = 'block';
            loadMoreBtn.disabled = false;
        } else {
            loadMoreBtn.style.display = 'none';
        }
    }
    
    showLoading() {
        const grid = document.getElementById('policyGrid');
        grid.setAttribute('aria-busy', 'true');
        if (!grid.childElementCount) {
            grid.innerHTML = '<li class="loading" role="status">加载中…</li>';
        }
        const loadMoreBtn = document.getElementById('loadMoreBtn');
        loadMoreBtn.disabled = true;
        loadMoreBtn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> 加载中...';
    }
    
    hideLoading() {
        document.getElementById('policyGrid').removeAttribute('aria-busy');
        const loadMoreBtn = document.getElementById('loadMoreBtn');
        loadMoreBtn.disabled = false;
        if (this.listFailed) {
            loadMoreBtn.style.display = 'block';
            loadMoreBtn.textContent = '加载失败，点击重试';
        } else {
            loadMoreBtn.innerHTML = '<i class="fas fa-plus"></i> 加载更多';
        }
    }
    
    showEmptyState() {
        const policyGrid = document.getElementById('policyGrid');
        policyGrid.innerHTML = `
            <li class="empty-state">
                <i class="fas fa-gavel"></i>
                <h3>暂无政策</h3>
                <p>当前筛选条件下没有找到相关政策</p>
            </li>
        `;
        
        document.getElementById('loadMoreBtn').style.display = 'none';
    }
    
    showError(message) {
        this.listFailed = true;
        const policyGrid = document.getElementById('policyGrid');
        if (this.currentPage === 1) {
            document.getElementById('policyCount').textContent = '';
            policyGrid.innerHTML = `
                <li class="empty-state">
                    <i class="fas fa-exclamation-triangle"></i>
                    <h3>加载失败</h3>
                    <p>${escapeHtml(message)}</p>
                </li>
            `;
        }
    }
    
    async showSearchSuggestions(query) {
        const version = ++this.suggestionVersion;
        try {
            const response = await fetch(`/api/policies/search_suggestions/?q=${encodeURIComponent(query)}`);
            if (response.ok) {
                const suggestions = await response.json();
                if (version === this.suggestionVersion) this.renderSearchSuggestions(suggestions);
            }
        } catch (error) {
            console.error('获取搜索建议失败:', error);
        }
    }
    
    renderSearchSuggestions(suggestions) {
        let suggestionsContainer = document.getElementById('searchSuggestions');
        
        if (!suggestionsContainer) {
            suggestionsContainer = document.createElement('div');
            suggestionsContainer.id = 'searchSuggestions';
            suggestionsContainer.className = 'search-suggestions';
            
            document.querySelector('.search-box').appendChild(suggestionsContainer);
        }
        
        if (suggestions.length === 0) {
            suggestionsContainer.style.display = 'none';
            return;
        }
        
        suggestionsContainer.innerHTML = suggestions.map(suggestion => 
            `<button type="button" class="suggestion-item" data-suggestion="${escapeHtml(suggestion)}">
                ${this.highlightQuery(suggestion, document.getElementById('searchInput').value)}
            </button>`
        ).join('');
        
        suggestionsContainer.style.display = 'block';
        
        const items = suggestionsContainer.querySelectorAll('.suggestion-item');
        items.forEach(item => {
            item.addEventListener('click', () => {
                const suggestion = item.dataset.suggestion;
                document.getElementById('searchInput').value = suggestion;
                this.handleSearch();
            });
        });
    }
    
    highlightQuery(text, query) {
        const safeText = escapeHtml(text || '');
        if (!query) return safeText;
        try {
            const escapedQuery = String(query).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
            return safeText.replace(new RegExp(`(${escapedQuery})`, 'gi'), '<strong>$1</strong>');
        } catch (e) {
            return safeText;
        }
    }
    
    hideSearchSuggestions() {
        clearTimeout(this.searchTimeout);
        this.suggestionVersion++;
        const suggestionsContainer = document.getElementById('searchSuggestions');
        if (suggestionsContainer) {
            suggestionsContainer.style.display = 'none';
        }
    }
}

document.addEventListener('DOMContentLoaded', () => {
    window.policyPage = new PolicyPage();
});

if (typeof module !== 'undefined' && module.exports) {
    module.exports = PolicyPage;
}
