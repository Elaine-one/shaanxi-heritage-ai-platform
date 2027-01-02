/**
 * 地图工具栏模块
 * 提供交通、路线、定位、全屏等功能
 */

(function() {
    'use strict';
    
    /**
     * 添加工具栏样式
     */
    function addToolbarStyles() {
        if (document.getElementById('map-toolbar-styles')) {
            return;
        }
        
        const style = document.createElement('style');
        style.id = 'map-toolbar-styles';
        style.textContent = `
            .map-toolbar {
                position: absolute;
                right: 10px;
                bottom: 122px;
                display: flex;
                flex-direction: column;
                gap: 4px;
                background: rgba(255, 255, 255, 0.95);
                border-radius: 4px;
                padding: 4px;
                box-shadow: 0 2px 6px rgba(0, 0, 0, 0.08);
                border: 1px solid #e5e1da;
                z-index: 1000;
            }
            .toolbar-btn {
                display: flex;
                flex-direction: column;
                align-items: center;
                justify-content: center;
                width: 44px;
                height: 44px;
                border-radius: 3px;
                cursor: pointer;
                transition: background-color 0.15s;
                color: #666;
                font-size: 12px;
                background: transparent;
                border: none;
            }
            .toolbar-btn[hidden] { display: none; }
            .toolbar-btn:hover {
                background: #f2e9df;
                color: #78382f;
            }
            .toolbar-btn svg {
                width: 18px; height: 18px;
                margin-bottom: 2px;
            }
            .toolbar-btn span {
                font-size: 11px;
            }
            .toolbar-btn.active {
                background: #f2e9df;
                color: #78382f;
            }
            .toolbar-btn:active {
                background: #e8ddd1;
            }
            @media (max-height: 660px) {
                .map-toolbar { flex-direction: row; right: 110px; bottom: 18px; gap: 2px; }
            }
            @media (max-width: 760px) {
                .map-toolbar { flex-direction: row; right: 12px; bottom: 144px; gap: 2px; }
            }
        `;
        document.head.appendChild(style);
    }
    
    /**
     * 显示提示消息
     * @param {string} message 消息内容
     */
    function showToast(message) {
        if (typeof window.showToast === 'function') {
            window.showToast(message);
            return;
        }
        
        let toast = document.getElementById('map-toolbar-toast');
        if (!toast) {
            toast = document.createElement('div');
            toast.id = 'map-toolbar-toast';
            toast.style.cssText = `
                position: fixed;
                bottom: 100px;
                right: 80px;
                background: rgba(0, 0, 0, 0.75);
                color: white;
                padding: 10px 20px;
                border-radius: 6px;
                font-size: 14px;
                z-index: 10000;
                opacity: 0;
                transition: opacity 0.3s;
                pointer-events: none;
            `;
            document.body.appendChild(toast);
        }
        
        toast.textContent = message;
        toast.style.opacity = '1';
        
        setTimeout(() => {
            toast.style.opacity = '0';
        }, 2000);
    }
    
    /**
     * 绑定工具栏事件
     * @param {HTMLElement} div 工具栏容器
     * @param {BMap.Map} mapInstance 地图实例
     */
    function bindToolbarEvents(div, mapInstance) {
        // 交通图层切换
        const trafficBtn = div.querySelector('#btn-traffic');
        let trafficLayer = null;
        
        trafficBtn.addEventListener('click', function() {
            this.setAttribute('aria-pressed', String(this.classList.toggle('active')));
            if (trafficLayer) {
                mapInstance.removeTileLayer(trafficLayer);
                trafficLayer = null;
                showToast('已关闭交通图层');
            } else {
                trafficLayer = new window.BMap.TrafficLayer();
                mapInstance.addTileLayer(trafficLayer);
                showToast('已开启交通图层');
            }
        });
        
        // 路线规划
        div.querySelector('#btn-transit').addEventListener('click', function() {
            // 地图中心可能只是区县参考点，不能作为路线终点。
            window.open('https://map.baidu.com/', '_blank', 'noopener,noreferrer');
            showToast('请在百度地图选择实际目的地');
        });
        
        // 定位功能
        div.querySelector('#btn-location').addEventListener('click', function() {
            if (navigator.geolocation) {
                showToast('正在定位...');
                navigator.geolocation.getCurrentPosition(
                    function(position) {
                        const point = new window.BMap.Point(
                            position.coords.longitude,
                            position.coords.latitude
                        );
                        
                        // 转换坐标（GPS坐标转百度坐标）
                        if (window.BMap.Convertor) {
                            const convertor = new window.BMap.Convertor();
                            convertor.translate([point], 1, 5, function(data) {
                                if (data.status === 0 && data.points.length > 0) {
                                    const baiduPoint = data.points[0];
                                    mapInstance.centerAndZoom(baiduPoint, 15);
                                    
                                    const marker = new window.BMap.Marker(baiduPoint);
                                    mapInstance.addOverlay(marker);
                                    marker.setAnimation(window.BMAP_ANIMATION_BOUNCE);
                                    setTimeout(() => marker.setAnimation(null), 2000);
                                    
                                    showToast('定位成功');
                                } else {
                                    showToast('当前位置坐标转换失败');
                                }
                            });
                        } else {
                            showToast('当前位置坐标转换失败');
                        }
                    },
                    function(error) {
                        let errorMsg = '无法获取您的位置';
                        switch (error.code) {
                            case error.PERMISSION_DENIED:
                                errorMsg = '定位权限被拒绝，请在浏览器设置中允许定位';
                                break;
                            case error.POSITION_UNAVAILABLE:
                                errorMsg = '位置信息不可用';
                                break;
                            case error.TIMEOUT:
                                errorMsg = '定位请求超时';
                                break;
                        }
                        showToast(errorMsg);
                        console.error('定位失败:', error);
                    },
                    {
                        enableHighAccuracy: true,
                        timeout: 10000,
                        maximumAge: 0
                    }
                );
            } else {
                showToast('您的浏览器不支持定位功能');
            }
        });
        
        const fullscreenBtn = div.querySelector('#btn-fullscreen');
        const stage = document.querySelector('.map-stage');
        fullscreenBtn.hidden = !document.fullscreenEnabled;
        fullscreenBtn.addEventListener('click', async () => {
            try {
                if (document.fullscreenElement) await document.exitFullscreen();
                else await stage.requestFullscreen();
            } catch {
                showToast('暂时无法切换全屏');
            }
        });
        document.addEventListener('fullscreenchange', () => {
            const active = document.fullscreenElement === stage;
            fullscreenBtn.querySelector('span').textContent = active ? '退出' : '全屏';
            fullscreenBtn.title = active ? '退出全屏' : '全屏显示地图';
        });
    }

    /**
     * 创建工具栏控件
     * @param {BMap.Map} mapInstance 地图实例
     */
    function createToolbar(mapInstance) {
        const div = document.createElement('div');
        div.className = 'map-toolbar';
        const controls = [
            ['traffic', '交通', '查看实时交通状况', 'M4 17v3m16-3v3M3 17v-6l3-7h12l3 7v6H3Zm1-7h16M6 13h2m8 0h2'],
            ['transit', '路线', '打开百度地图选择目的地', 'M5 5h10a3.5 3.5 0 0 1 0 7H8a3.5 3.5 0 0 0 0 7h12m-4-4 4 4-4 4M5 3a2 2 0 1 0 .01 0'],
            ['location', '定位', '定位到当前位置', 'M12 1v4m0 14v4M1 12h4m14 0h4M12 4a8 8 0 1 0 .01 0M12 10a2 2 0 1 0 .01 0'],
            ['fullscreen', '全屏', '全屏显示地图', 'M9 4H4v5m11-5h5v5M4 15v5h5m11-5v5h-5'],
        ];
        div.innerHTML = controls.map(([id, label, title, path]) => `
            <button class="toolbar-btn" type="button" id="btn-${id}" title="${title}">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"
                     stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${path}"/></svg>
                <span>${label}</span>
            </button>`).join('');
        div.querySelector('#btn-traffic').setAttribute('aria-pressed', 'false');

        // 添加样式
        addToolbarStyles();
        
        // 绑定事件
        bindToolbarEvents(div, mapInstance);
        
        // 添加到地图容器
        mapInstance.getContainer().appendChild(div);
        
        return div;
    }
    
    /**
     * 添加控件提示
     */
    function addTooltips() {
        setTimeout(() => {
            const zoomControls = document.querySelectorAll('.BMap_stdMpZoom');
            zoomControls.forEach(ctrl => {
                ctrl.title = '缩放地图：滚轮或点击 +/- 按钮';
            });
            
            const mapTypeControls = document.querySelectorAll('.BMap_mapType');
            mapTypeControls.forEach(ctrl => {
                ctrl.title = '切换地图模式：地图/卫星/混合';
            });
            
            const panControls = document.querySelectorAll('.BMap_stdMpPan');
            panControls.forEach(ctrl => {
                ctrl.title = '拖拽移动地图';
            });
        }, 1000);
    }
    
    // 导出模块
    window.MapToolbar = {
        create: createToolbar,
        addTooltips: addTooltips
    };
    
})();
