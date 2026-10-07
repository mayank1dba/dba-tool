// App-wide CSRF protection — browser side.
//
// Wraps the global `fetch` once so every existing and future mutating
// fetch() call in any module automatically carries a valid X-CSRF-Token
// header, with zero per-call-site changes required. Safe methods
// (GET/HEAD/OPTIONS) are left untouched. If a caller already set its own
// X-CSRF-Token header, that value is kept as-is (never overwritten).
(function () {
    var MUTATING_METHODS = ["POST", "PUT", "PATCH", "DELETE"];
    var originalFetch = window.fetch.bind(window);

    function csrfToken() {
        var meta = document.querySelector('meta[name="csrf-token"]');
        return meta ? meta.getAttribute("content") : "";
    }
    window.csrfToken = csrfToken;

    window.fetch = function (input, init) {
        init = init || {};
        var method = (init.method || "GET").toString().toUpperCase();
        if (MUTATING_METHODS.indexOf(method) !== -1) {
            var headers = new Headers(init.headers || {});
            if (!headers.has("X-CSRF-Token")) {
                headers.set("X-CSRF-Token", csrfToken());
            }
            init = Object.assign({}, init, { headers: headers });
        }
        return originalFetch(input, init);
    };
})();
