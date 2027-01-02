// 保留原 select 的表单与 change 契约，用同一套可键盘操作的弹层呈现选项。
(() => {
    const instances = new Map();
    let active = null, sequence = 0;
    const chevron = '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="m5 7.5 5 5 5-5"/></svg>';

    class SelectControl {
        constructor(select) {
            this.select = select;
            this.wrapper = document.createElement('span');
            this.wrapper.className = 'unified-select';
            this.trigger = document.createElement('button');
            this.trigger.type = 'button';
            this.trigger.className = 'unified-select-trigger';
            this.trigger.setAttribute('role', 'combobox');
            this.trigger.setAttribute('aria-haspopup', 'listbox');
            this.trigger.setAttribute('aria-expanded', 'false');
            const name = select.getAttribute('aria-label') || [...(select.labels?.[0]?.childNodes || [])].filter(node => node.nodeType === 3).map(node => node.textContent.trim()).join(' ') || '选择选项';
            this.trigger.setAttribute('aria-label', name);
            this.trigger.innerHTML = '<span class="unified-select-value"></span>' + chevron;
            this.menu = document.createElement('div');
            this.menu.id = 'unified-select-menu-' + ++sequence;
            this.menu.className = 'unified-select-menu';
            this.menu.setAttribute('popover', 'manual');
            this.menu.setAttribute('role', 'listbox');
            this.menu.setAttribute('aria-label', name);
            this.trigger.setAttribute('aria-controls', this.menu.id);
            select.after(this.wrapper);
            this.wrapper.append(this.trigger, this.menu);
            select.hidden = true;
            select.setAttribute('data-select-native', '');
            this.trigger.onclick = () => this.opened ? this.close() : this.open();
            this.trigger.onkeydown = event => this.keydown(event);
            select.addEventListener('change', () => this.sync());
            select.addEventListener('invalid', event => { event.preventDefault(); this.trigger.setAttribute('aria-invalid','true'); this.trigger.focus(); });
            select.form?.addEventListener('reset', () => queueMicrotask(() => this.sync()));
            this.observer = new MutationObserver(() => { this.close(); this.sync(); });
            this.observer.observe(select, {subtree:true, childList:true, attributes:true, attributeFilter:['disabled','selected','value','label']});
            [...(select.labels || [])].forEach(label => label.addEventListener('click', event => {
                if (!this.wrapper.contains(event.target) && !event.target.closest('input,button,a,textarea')) { event.preventDefault(); this.trigger.focus(); }
            }));
            this.sync();
        }

        sync() {
            this.trigger.disabled = this.select.disabled;
            this.trigger.setAttribute('aria-required', String(this.select.required));
            this.trigger.querySelector('.unified-select-value').textContent = this.select.selectedOptions[0]?.textContent || '请选择';
            if (this.select.disabled && this.opened) this.close();
        }

        open() {
            if (this.select.disabled) return;
            active?.close();
            active = this;
            this.opened = true;
            this.highlighted = this.select.selectedIndex;
            this.menu.replaceChildren();
            [...this.select.options].forEach((option, index) => {
                const item = document.createElement('button');
                item.type = 'button'; item.tabIndex = -1; item.className = 'unified-select-option';
                item.id = this.menu.id + '-option-' + index;
                item.setAttribute('role', 'option');
                item.setAttribute('aria-selected', String(index === this.select.selectedIndex));
                item.disabled = option.disabled;
                const text = document.createElement('span'); text.textContent = option.textContent;
                const mark = document.createElement('span'); mark.className = 'unified-select-check'; mark.textContent = '✓'; mark.setAttribute('aria-hidden','true');
                item.append(text, mark);
                item.onpointerdown = event => event.preventDefault();
                item.onclick = () => this.choose(index);
                item.onpointermove = () => this.highlight(index);
                this.menu.append(item);
            });
            this.trigger.setAttribute('aria-expanded','true');
            this.wrapper.classList.add('is-open');
            this.menu.showPopover();
            this.position();
            this.highlight(this.highlighted);
        }

        position() {
            const box = this.trigger.getBoundingClientRect();
            // 弹层位于顶层，使用触发器实际的边框宽度，长选项在菜单内换行。
            const viewport = document.documentElement?.clientWidth || innerWidth;
            const width = Math.min(box.width, viewport);
            const left = Math.max(0, Math.min(box.left, viewport - width));
            const below = innerHeight - box.bottom - 16, above = box.top - 16;
            const upwards = below < 180 && above > below;
            this.wrapper.classList.toggle('opens-up', upwards);
            const limit = Math.max(80, Math.min(360, upwards ? above : below));
            Object.assign(this.menu.style, { width: width + 'px', maxHeight: limit + 'px', left: left + 'px' });

            // 长选项可以换行，按实际行高收齐菜单下沿，避免首次展开时露出半行。
            if (this.menu.scrollHeight > this.menu.clientHeight) {
                const inset = this.menu.firstElementChild.offsetTop;
                let bottom = 0;
                for (const option of this.menu.children) {
                    const edge = option.offsetTop + option.offsetHeight;
                    if (edge + inset > this.menu.clientHeight) break;
                    bottom = edge;
                }
                if (bottom) {
                    const border = this.menu.offsetHeight - this.menu.clientHeight;
                    this.menu.style.maxHeight = (bottom + inset + border) + 'px';
                }
            }
            this.menu.style.top = (upwards ? box.top - this.menu.getBoundingClientRect().height : box.bottom) + 'px';
        }

        close() {
            if (!this.opened) return;
            this.opened = false;
            this.menu.hidePopover();
            this.trigger.setAttribute('aria-expanded','false');
            this.trigger.removeAttribute('aria-activedescendant');
            this.wrapper.classList.remove('is-open', 'opens-up');
            if (active === this) active = null;
        }

        choose(index) {
            if (!this.select.options[index] || this.select.options[index].disabled) return;
            const changed = this.select.selectedIndex !== index;
            this.select.selectedIndex = index;
            this.trigger.removeAttribute('aria-invalid');
            this.sync();
            this.close();
            this.trigger.focus({preventScroll:true});
            if (changed) {
                this.select.dispatchEvent(new Event('input',{bubbles:true}));
                this.select.dispatchEvent(new Event('change',{bubbles:true}));
            }
        }

        highlight(index) {
            if (!this.select.options[index] || this.select.options[index].disabled) return;
            this.highlighted = index;
            [...this.menu.children].forEach((item,i) => item.classList.toggle('is-highlighted',i===index));
            const item = this.menu.children[index];
            this.trigger.setAttribute('aria-activedescendant',item.id);
            if (item.offsetTop < this.menu.scrollTop) this.menu.scrollTop = item.offsetTop;
            else if (item.offsetTop + item.offsetHeight > this.menu.scrollTop + this.menu.clientHeight) this.menu.scrollTop = item.offsetTop + item.offsetHeight - this.menu.clientHeight;
        }

        keydown(event) {
            if (event.key === 'Tab') { this.close(); return; }
            if (event.key === 'Escape' && this.opened) { event.preventDefault(); event.stopPropagation(); this.close(); return; }
            if (['Enter',' '].includes(event.key)) { event.preventDefault(); this.opened ? this.choose(this.highlighted) : this.open(); return; }
            if (['ArrowDown','ArrowUp','Home','End'].includes(event.key)) {
                event.preventDefault();
                if (!this.opened) { this.open(); return; }
                const enabled = [...this.select.options].map((option,index)=>option.disabled?-1:index).filter(index=>index>=0);
                const current = enabled.indexOf(this.highlighted);
                const target = event.key === 'Home' ? 0 : event.key === 'End' ? enabled.length-1 : Math.max(0,Math.min(enabled.length-1,current+(event.key==='ArrowDown'?1:-1)));
                this.highlight(enabled[target]);
            } else if (event.key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey) {
                if (!this.opened) this.open();
                const index = [...this.select.options].findIndex(option=>!option.disabled && option.textContent.trim().toLowerCase().startsWith(event.key.toLowerCase()));
                if (index >= 0) this.highlight(index);
            }
        }
    }

    document.addEventListener('pointerdown', event => { if (active && !active.wrapper.contains(event.target)) active.close(); });
    document.addEventListener('scroll', event => { if (active && !active.menu.contains(event.target)) active.close(); },true);
    document.addEventListener('close', () => active?.close(),true);
    window.addEventListener('resize', () => active?.close());
    window.UnifiedSelect = {
        enhance(root = document) {
            instances.forEach((control,select) => { if (!select.isConnected) { control.close(); control.observer.disconnect(); instances.delete(select); } });
            root.querySelectorAll('select[data-unified-select]').forEach(select => { if (!instances.has(select) && !select.multiple && typeof HTMLElement.prototype.showPopover === 'function') instances.set(select,new SelectControl(select)); });
        },
        refresh(root = document) { instances.forEach((control,select) => { if (root.contains(select)) control.sync(); }); },
        closeAll() { active?.close(); }
    };
    document.addEventListener('DOMContentLoaded', () => window.UnifiedSelect.enhance());
})();
