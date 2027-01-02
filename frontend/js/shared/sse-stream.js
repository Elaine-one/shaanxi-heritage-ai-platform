/*
 * Shared SSE error/terminal classification for the two conversation entries.
 *
 * A server-sent `error` frame is a MessageEvent with string data; a native
 * transport error is an Event with no data. Both dispatch under the same
 * "error" name, so the decision must not live in each page as a different
 * guess. The helpers are pure and deliberately do not close or reconnect; the
 * page owns its EventSource and its user-facing state.
 */
(function (root) {
    'use strict';

    function isNamedErrorFrame(event) {
        return typeof event?.data === 'string';
    }

    function nativeErrorAction({ closed, readyState, errorStreak, limit }) {
        if (closed) return 'ignore';
        if (readyState === 2 || errorStreak >= limit) return 'lost';
        return 'reconnecting';
    }

    function terminalOutcome(status) {
        if (status === 'completed') return 'completed';
        if (status === 'failed') return 'failed';
        if (status === 'cancelled') return 'cancelled';
        if (status === 'waiting_for_user') return 'waiting';
        if (status === 'running' || status === 'queued') return 'running';
        return 'unknown';
    }

    root.C71SseStream = { isNamedErrorFrame, nativeErrorAction, terminalOutcome };
}(typeof window !== 'undefined' ? window : globalThis));
