// 名录层级和地域采用多值关系，主标签和代表点仅用于浏览。
window.HeritageFilters = {
    initFilters(data, regions) {
        const levels = [...new Set(data.flatMap(item => item.levels))].filter(Boolean);
        const categories = new Map(data.map(item => [item.category_id, item.category]));
        const selectors = [
            ['level', levels.map(level => [level, level])],
            ['category', [...categories]],
            ['region', regions.map(region => [region.id, region.name])]
        ];
        for (const [name, choices] of selectors) {
            const select = document.getElementById(`map-${name}-filter`);
            const previous = select.value;
            select.replaceChildren(new Option('全部', ''));
            for (const [key, label] of choices) select.add(new Option(label, key));
            select.value = choices.some(([key]) => key === previous) ? previous : '';
            select.onchange = () => {
                this.applyFilters(data);
                if (name === 'region' && select.value) window.MapCore.revealRegion();
            };
        }
        document.getElementById('map-expand-points').onchange = () => {
            window.MapCore.addMarkers(window.currentHeritageData);
            window.MapCore.refreshSelection(window.currentHeritageData);
        };
        window.UnifiedSelect?.refresh();
        this.applyFilters(data);
    },
    applyFilters(data) {
        const level = document.getElementById('map-level-filter').value;
        const category = document.getElementById('map-category-filter').value;
        const region = document.getElementById('map-region-filter').value;
        const projects = data.filter(item =>
            (!level || item.levels.includes(level)) &&
            (!category || category === item.category_id) &&
            (!region || item.region_ids.includes(region))
        );
        // 跨市项目仍按项目计数。所选地区没有点位时保留列表，不借用其他市的概览点。
        const filtered = region ? projects.map(item => ({
            ...item, points: (item.points || []).filter(point => point.region_ids?.includes(region))
        })) : projects;
        window.currentHeritageData = filtered;
        const preview = document.getElementById('heritage-preview');
        const keep = !preview.hidden && filtered.some(item => String(item.id) === preview.dataset.projectId);
        if (!keep) {
            preview.hidden = true;
            delete preview.dataset.projectId;
            window.MapCore.clearSelection();
        }
        window.updateFilteredProjectList(filtered);
        window.MapCore.addMarkers(filtered);
        if (keep) window.MapCore.refreshSelection(filtered);
    }
};
