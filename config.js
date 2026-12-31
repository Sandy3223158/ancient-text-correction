// ============ 前后端分离配置 ============
// 后端 API 地址。留空 = 前后端同源（默认，本地运行 server.py 时）。
// 云端共享（方案三）时，把下面这行改成你的后端服务器地址，例如：
//   window.API_BASE = "http://123.45.67.89:5000";
//   window.API_BASE = "https://你的域名";
window.API_BASE = window.API_BASE || "";

// 自动给所有 fetch("/api/...") 加上 API_BASE 前缀，无需逐个改各页面的代码
(function () {
  var _origFetch = window.fetch;
  window.fetch = function (url, options) {
    if (typeof url === "string" && url.indexOf("/api/") === 0 && window.API_BASE) {
      url = window.API_BASE + url;
    }
    options = options || {};
    // 自动附加用户 token 到所有 /api/ 请求（登录/注册接口本身不需要）
    var token = localStorage.getItem("gj_token");
    if (token) {
      options.headers = options.headers || {};
      if (!options.headers["Authorization"]) {
        options.headers["Authorization"] = "Bearer " + token;
      }
    }
    var p = _origFetch(url, options);
    // 统一处理 token 失效：/api/ 返回 401（排除登录/注册接口本身的 401）→ 清 token 跳登录页
    return p.then(function (resp) {
      if (resp.status === 401 && typeof url === "string" && url.indexOf("/api/") !== -1) {
        var isAuth = url.indexOf("/api/login") !== -1 || url.indexOf("/api/register") !== -1;
        if (!isAuth) {
          var now = Date.now();
          if (!window.__gj401ts || now - window.__gj401ts > 3000) {
            window.__gj401ts = now;
            localStorage.removeItem("gj_token");
            localStorage.removeItem("gj_current_user");
            alert("登录已过期，请重新登录");
            if (typeof location !== "undefined" && location.pathname.indexOf("login.html") === -1) {
              location.href = "login.html";
            }
          }
        }
      }
      return resp;
    });
  };
})();
