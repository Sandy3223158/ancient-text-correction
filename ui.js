// ================= 全局界面设置 & 通用工具 =================
// 版本号：每次更新 +0.01
var APP_VERSION = "2.1.1";

// favicon（全站统一，注入一次）
(function () {
  if (document.querySelector("link[rel~='icon']")) return;
  var svg = "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><rect width='100' height='100' rx='20' fill='#8b1e1e'/><text x='50' y='72' font-size='60' text-anchor='middle' fill='#ffffff' font-family='serif'>古</text></svg>";
  var link = document.createElement("link");
  link.rel = "icon";
  link.href = "data:image/svg+xml," + encodeURIComponent(svg);
  document.head.appendChild(link);
})();

// 核对状态标签样式（全站统一，注入一次）
var _statusInjected = false;
function ensureStatusStyle() {
  if (_statusInjected) return;
  _statusInjected = true;
  var el = document.createElement("style");
  el.id = "ui-status-style";
  el.textContent =
    ".lib-status,.r-status{display:inline-block;font-size:12px;padding:1px 8px;border-radius:4px;border:1px solid;white-space:nowrap;}" +
    ".status-pending{color:#8a7a66;border-color:#c9bda9;background:#f4efe6;}" +
    ".status-done{color:#1e7a1e;border-color:#a5d6a5;background:#e8f5e8;}" +
    ".status-final{color:#8a6d00;border-color:#e0c060;background:#fbf3d5;}" +
    ".lib-status-sel{font-size:12px;padding:1px 4px;border-radius:4px;border:1px solid #ccc;background:#fff;}";
  document.head.appendChild(el);
}

// 读取界面设置 {size, color, family, dark}
function loadSettings() {
  try { return JSON.parse(localStorage.getItem("gj_settings")) || {}; } catch (e) { return {}; }
}
// 应用界面设置（字体大小/颜色/字体 + 深色模式）
function applySettings() {
  var s = loadSettings();
  var css = "";
  if (s.size) css += "html{font-size:" + s.size + "px !important;}";
  if (s.family) css += "body,body *{font-family:" + s.family + ",serif !important;}";
  if (s.color) css += "body{color:" + s.color + " !important;}";
  var st = document.getElementById("ui-settings-style");
  if (!st) { st = document.createElement("style"); st.id = "ui-settings-style"; document.head.appendChild(st); }
  st.textContent = css;
  ensureDarkStyle();
  ensureMobileStyle();
  ensureStatusStyle();
  // 深色模式：加在 <html> 上（脚本在 head 中运行时 body 尚未解析，用 documentElement 才能立即生效）
  document.documentElement.classList.toggle("dark", !!s.dark);
}

// 深色模式样式（只注入一次）
var _darkInjected = false;
function ensureDarkStyle() {
  if (_darkInjected) return;
  _darkInjected = true;
  var el = document.createElement("style");
  el.id = "ui-dark-style";
  el.textContent =
    "html.dark body{background:#16161a !important;color:#d8d8dc !important;}" +
    "html.dark .card,html.dark .panel,html.dark .ocr-panel,html.dark .library-view,html.dark .lib-item,html.dark .select-panel,html.dark .seg-panel,html.dark .auth-box,html.dark .profile-card,html.dark .preview,html.dark .shelf-grid,html.dark .dev-list{background:#222228 !important;border-color:#3a3a42 !important;color:#d8d8dc !important;}" +
    "html.dark h1,html.dark h2,html.dark h3,html.dark h4,html.dark label{color:#e2e2e6 !important;}" +
    "html.dark input,html.dark textarea,html.dark select{background:#2a2a30 !important;color:#e0e0e4 !important;border-color:#44444c !important;}" +
    "html.dark .lib-empty,html.dark .hint{color:#8a8a92 !important;}" +
    "html.dark #sourceText{color:#d0d0d4 !important;background:transparent !important;}" +
    "html.dark .char{color:#d0d0d4;}" +
    "html.dark .char.suspicious{background:#6b4a00 !important;color:#ffe9b0 !important;}" +
    "html.dark .pager-btn,html.dark .btn-reset{background:#2e2e34 !important;color:#d0d0d4 !important;border-color:#44444c !important;}" +
    "html.dark .pager-btn.current{background:#8b1e1e !important;color:#fff !important;}";
  document.head.appendChild(el);
}

// 手机适配基础样式（只注入一次，作用于所有页面）
var _mobileInjected = false;
function ensureMobileStyle() {
  if (_mobileInjected) return;
  _mobileInjected = true;
  var el = document.createElement("style");
  el.id = "ui-mobile-style";
  el.textContent =
    "@media (max-width:640px){" +
    "body{padding:8px !important;}" +
    "header{padding:12px 14px !important;}" +
    ".card,.panel,.ocr-panel,.library-view,.preview{padding:12px !important;}" +
    ".wrap{max-width:100% !important;}" +
    "#userArea a,#userArea button,.nav-tab,.ocr-rotate button,#btnOcr,#btnSave,#btnClose,.lib-open,.lib-del{min-height:44px;white-space:nowrap;flex-shrink:0;}" +
    "#userArea{flex-wrap:wrap;gap:8px;}" +
    "#userArea a{padding:8px 10px;font-size:13px;}" +
    "}";
  document.head.appendChild(el);
}
// 显示名：昵称 > 「是+UID+呀」 > 手机号
function displayNameFor(acc, phone) {
  if (acc && acc.nickname) return acc.nickname;
  if (acc && acc.uid !== undefined && acc.uid !== null && acc.uid !== "") return "是" + acc.uid + "呀";
  return phone || "";
}
// 头像文字：有昵称(非默认「是UID呀」)取昵称最后一字，否则取 UID 末两位
function avatarTextFor(acc, phone) {
  if (acc && acc.nickname) {
    const def = (acc && acc.uid !== undefined && acc.uid !== null && acc.uid !== "") ? ("是" + acc.uid + "呀") : "";
    if (acc.nickname !== def) return acc.nickname.slice(-1);
  }
  if (acc && acc.uid !== undefined && acc.uid !== null && acc.uid !== "") {
    return String(acc.uid).slice(-2);
  }
  return (phone || "古").slice(-1);
}

// ================= 成就系统 =================
// 成就：名称 + 达成条件；达成日期由达成当天自动记录；不会重复获得
var ACHIEVEMENTS = [
  { id: "nickname", name: "改名卡生效中", cond: "修改昵称" },
  { id: "comment", name: "咱们论道论道", cond: "发表一条评论" }
];
var ACH_KEY = "gj_achievements";

function currentUser() {
  return localStorage.getItem("gj_current_user") || "";
}
function adminToken() {
  return localStorage.getItem("gj_admin_token") || "";
}
function loadAchievements() {
  try { return JSON.parse(localStorage.getItem(ACH_KEY)) || {}; } catch (e) { return {}; }
}
function achievementsFor(phone) {
  return loadAchievements()[phone] || [];
}
function hasAchievement(phone, id) {
  return achievementsFor(phone).some(function (a) { return a.id === id; });
}
// 发放成就；已获得则返回 false 不重复发放
function grantAchievement(id) {
  var phone = currentUser();
  if (!phone) return false;
  var def = null;
  for (var i = 0; i < ACHIEVEMENTS.length; i++) { if (ACHIEVEMENTS[i].id === id) { def = ACHIEVEMENTS[i]; break; } }
  if (!def) return false;
  if (hasAchievement(phone, id)) return false;
  var all = loadAchievements();
  var list = all[phone] || [];
  var rec = { id: def.id, name: def.name, cond: def.cond, date: new Date().toLocaleDateString("zh-CN") };
  list.push(rec);
  all[phone] = list;
  localStorage.setItem(ACH_KEY, JSON.stringify(all));
  showAchievementPopup(rec);
  return true;
}
// 全屏成就提示（任意页面触发）
function showAchievementPopup(rec) {
  var box = document.getElementById("ach-popup");
  if (!box) {
    box = document.createElement("div");
    box.id = "ach-popup";
    box.innerHTML = '<div class="ach-card"><div class="ach-title">🏆 成就达成</div><div class="ach-name"></div><div class="ach-cond"></div><div class="ach-date"></div></div>';
    var st = document.createElement("style");
    st.textContent =
      "#ach-popup{position:fixed;inset:0;z-index:9999;display:none;align-items:center;justify-content:center;background:rgba(0,0,0,.6);}" +
      "#ach-popup .ach-card{background:linear-gradient(160deg,#2a1a0a,#4a2a0a);color:#fff;border:1px solid #f0c674;border-radius:14px;padding:32px 44px;text-align:center;box-shadow:0 0 50px rgba(240,198,116,.5);max-width:88vw;}" +
      "#ach-popup .ach-title{font-size:18px;color:#f0c674;margin-bottom:14px;letter-spacing:2px;}" +
      "#ach-popup .ach-name{font-size:26px;font-weight:700;margin-bottom:10px;}" +
      "#ach-popup .ach-cond{font-size:14px;opacity:.85;margin-bottom:6px;}" +
      "#ach-popup .ach-date{font-size:12px;opacity:.6;}";
    document.head.appendChild(st);
    document.body.appendChild(box);
  }
  box.querySelector(".ach-name").textContent = rec.name;
  box.querySelector(".ach-cond").textContent = "达成条件：" + rec.cond;
  box.querySelector(".ach-date").textContent = "达成日期：" + rec.date;
  box.style.display = "flex";
  clearTimeout(box._t);
  box._t = setTimeout(function () { box.style.display = "none"; }, 2600);
  box.onclick = function () { box.style.display = "none"; };
}

// 等级徽章样式：1-9 普通，10-19 加粗，20+ 加粗 + 每10级换边框色
function levelBadgeStyle(level) {
  level = parseInt(level, 10) || 1;
  var colors = ["#e74c3c", "#e67e22", "#f1c40f", "#2ecc71", "#1abc9c", "#3498db", "#9b59b6", "#e84393", "#7f8c8d"];
  var css = "display:inline-block;";
  if (level >= 10) css += "font-weight:bold;";
  if (level >= 20) {
    var idx = Math.floor((level - 20) / 10) % colors.length;
    css += "border:2px solid " + colors[idx] + ";border-radius:6px;padding:1px 8px;";
  }
  return css;
}

applySettings();
