(function() {
    'use strict';

    function showErrorMessage(message, containerId = null) {
        const text = String(message == null ? '' : message);
        if (containerId) {
            const container = document.getElementById(containerId);
            if (container) {
                container.textContent = '';
                const node = document.createElement('div');
                node.className = 'error-message';
                node.textContent = text;
                container.appendChild(node);
                return;
            }
        }
        const errorContainer = document.createElement('div');
        errorContainer.className = 'error-message';
        errorContainer.textContent = text;
        const mainContent = document.querySelector('.main-content') || document.body;
        if (mainContent) {
            mainContent.prepend(errorContainer);
            setTimeout(() => errorContainer.remove(), 5000);
        }
    }

    window.notify = function(message, type) {
        type = type || 'info';
        if (typeof NotificationManager !== 'undefined' && NotificationManager[type]) {
            NotificationManager[type](message);
        } else {
            alert(message);
        }
    };

    window.Notify = {
        showErrorMessage
    };
})();
