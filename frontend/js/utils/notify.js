(function() {
    'use strict';

    window.notify = function(message, type) {
        type = type || 'info';
        if (typeof NotificationManager !== 'undefined' && NotificationManager[type]) {
            NotificationManager[type](message);
        } else {
            alert(message);
        }
    };
})();
