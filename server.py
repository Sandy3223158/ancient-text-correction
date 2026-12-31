# -*- coding: utf-8 -*-
"""
古籍文本智能纠错审核系统 —— 后端服务（Flask + SQLite）

模块结构（按功能分块，便于阅读与维护）：
  1. 鉴权系统      —— token 签发/校验、密码哈希、节流
  2. 工具函数      —— 配置读取、数据库建表（init_db）、形近字库
  3. OCR 识别      —— 百度 accurate + 千问 qwen-vl-ocr 双引擎、横竖排自动识别
  4. 大模型分析    —— 上下文纠错、易错字库、断句、原文出处检索、易混字二次确认
  5. 接口层        —— 认证 / 识别 / 草稿箱 / 成果库 / 个人成果库 / 质疑赞同 / 争议裁决 / 警告 / 公告 / 积分 / 账号
  6. 积分治理      —— 积分前6名自动当管理员、系统管理员、排行榜、每日扣分
  7. 静态页面      —— 托管前端 HTML + 安全响应头

启动： python server.py  （浏览器打开 http://127.0.0.1:5000/ ）
"""

import os
import sys
import json
import re
import base64
import difflib
import sqlite3
import tempfile
import datetime
import functools
import time
import threading
import secrets
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, request, jsonify, send_from_directory
from werkzeug.security import generate_password_hash, check_password_hash
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
import requests
from opencc import OpenCC
import io
from PIL import Image

if getattr(sys, "frozen", False):
    # PyInstaller 打包后：配置文件/数据库放 exe 旁边，静态网页在打包数据目录里
    APP_DIR = os.path.dirname(sys.executable)
    STATIC_DIR = sys._MEIPASS
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
    STATIC_DIR = APP_DIR
DB_FILE = os.path.join(APP_DIR, "records.db")
CONFIG_FILE = os.path.join(APP_DIR, "config.json")

app = Flask(__name__)

_cc_t2s = OpenCC("t2s")   # 繁体转简体
_cc_s2t = OpenCC("s2t")   # 简体转繁体


# ============================================================
# 鉴权系统：token + 密码哈希 + 节流
# ============================================================
# token 签名密钥：优先环境变量，否则用固定值（生产环境务必用环境变量覆盖）
_TOKEN_SECRET = os.environ.get("TOKEN_SECRET", "").strip()
if not _TOKEN_SECRET:
    _TOKEN_SECRET = secrets.token_hex(32)
    print("[警告] 未设置 TOKEN_SECRET 环境变量，已使用临时随机密钥（重启后所有登录将失效）。建议设置强随机 TOKEN_SECRET。", file=sys.stderr)
_token_signer = URLSafeTimedSerializer(_TOKEN_SECRET, salt="gj-auth")

# 简单内存节流：key -> [时间戳列表]
_RATE_BUCKETS = {}


def make_token(payload, max_age=30 * 24 * 3600):
    """签发签名 token（默认 30 天有效）。"""
    return _token_signer.dumps(payload)


def verify_token(token):
    """校验 token，返回 payload 或 None。"""
    if not token:
        return None
    try:
        return _token_signer.loads(token, max_age=30 * 24 * 3600)
    except (BadSignature, SignatureExpired):
        return None


def _legacy_djb2(s):
    """旧版前端 djb2 哈希（用于老账号密码迁移验证）。"""
    h = 5381
    for ch in s:
        h = ((h << 5) + h) + ord(ch)
        h = h & 0xffffffff
    return "h" + format(h, "x")


def _token_from_request():
    token = request.headers.get("Authorization", "").replace("Bearer", "").strip()
    if not token:
        token = request.args.get("token", "") or (request.get_json(silent=True) or {}).get("token", "")
    return token


def current_phone():
    """从 token 解析当前登录用户的手机号（未登录返回 None）。"""
    data = verify_token(_token_from_request())
    return data.get("phone") if data else None


def _admin_token():
    token = request.headers.get("X-Admin-Token", "").strip()
    if not token:
        token = request.args.get("admin_token", "") or (request.get_json(silent=True) or {}).get("admin_token", "")
    return token



def require_user(f):
    """要求登录（普通用户 token）。"""
    @functools.wraps(f)
    def wrapper(*args, **kwargs):
        if not current_phone():
            return jsonify({"success": False, "error": "未登录"}), 401
        return f(*args, **kwargs)
    return wrapper




def rate_limited(key, limit, window=60):
    """简易节流：window 秒内最多 limit 次，超限返回 True。"""
    now = time.time()
    bucket = _RATE_BUCKETS.setdefault(key, [])
    bucket[:] = [t for t in bucket if now - t < window]
    if len(bucket) >= limit:
        return True
    bucket.append(now)
    return False


def _mask_phone(p):
    """手机号脱敏：188****8888。"""
    if not p or len(p) != 11:
        return p
    return p[:3] + "****" + p[7:]


# ---------- 工具 ----------
def load_config():
    cfg = {}
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}
    # 环境变量优先：密钥可放环境变量里，避免随文件夹一起泄露
    env_ak = os.environ.get("BAIDU_API_KEY", "").strip()
    env_sk = os.environ.get("BAIDU_SECRET_KEY", "").strip()
    if env_ak:
        cfg["api_key"] = env_ak
    if env_sk:
        cfg["secret_key"] = env_sk
    env_qk = os.environ.get("QWEN_API_KEY", os.environ.get("DASHSCOPE_API_KEY", "")).strip()
    if env_qk:
        cfg["qwen_api_key"] = env_qk
    env_dk = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if env_dk:
        cfg["deepseek_api_key"] = env_dk
    return cfg


_GUIDE_ANNOUNCEMENT = """【系统使用指南】

一、草稿箱
保存未完成的纠错结果，仅自己可见。草稿可随时点「继续编辑」回到工作台接着修改，也可点「提交到成果库」直接提交审核。

二、成果库
存放管理员审核通过的纠错成果，所有用户可见、可用。成果中的纠错信息会自动写入易错字库，让系统的辨别能力越用越强。

三、管理员审核机制
提交到成果库的成果需管理员审核，通过后才公开进入成果库。管理员由积分排名前 6 的用户自动担任；系统管理员（唯一）拥有最高权限。

四、积分计算规则
· 每天登录并使用工作台：+20 积分
· 提交成果库且管理员审核通过：+字数×1 积分
· 对成果库中的字赞同/质疑，最终与管理员裁决一致：+50 积分/次
· 每人每天最多赞同 20 次、质疑 20 次

五、管理员权限与产生标准
管理员由积分排名前 6 的用户自动担任，6 人权力职责相同、不分先后，负责审核成果、裁决争议（至少 3 个管理员做决定后按多数执行）。系统管理员可终裁争议与警告，权限高于管理员。"""


def init_db():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user TEXT,
            title TEXT,
            op TEXT,
            wrong TEXT,
            correct TEXT,
            desc TEXT,
            time TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS drafts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user TEXT,
            name TEXT,
            content TEXT,
            suspicious TEXT DEFAULT '[]',
            image TEXT DEFAULT '',
            source TEXT DEFAULT '',
            time TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user TEXT,
            author_name TEXT DEFAULT '',
            name TEXT,
            content TEXT,
            image TEXT DEFAULT '',
            source TEXT DEFAULT '',
            status TEXT DEFAULT '待核对',
            time TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS likes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user TEXT,
            result_id INTEGER,
            time TEXT,
            UNIQUE(user, result_id)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            result_id INTEGER,
            user TEXT,
            content TEXT,
            time TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS announcements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            content TEXT,
            time TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS accounts (
            phone TEXT PRIMARY KEY,
            uid INTEGER,
            pass TEXT DEFAULT '',
            nickname TEXT DEFAULT '',
            signature TEXT DEFAULT '',
            avatar TEXT DEFAULT ''
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS votes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            result_id INTEGER,
            char_pos INTEGER,
            user TEXT,
            vote_type TEXT,
            time TEXT,
            UNIQUE(result_id, char_pos, user)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS disputes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            result_id INTEGER,
            char_pos INTEGER,
            char TEXT,
            status TEXT DEFAULT 'pending',
            time TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS admin_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dispute_id INTEGER,
            admin_phone TEXT,
            decision TEXT,
            new_char TEXT DEFAULT '',
            time TEXT,
            UNIQUE(dispute_id, admin_phone)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS warnings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target_phone TEXT,
            admin_phone TEXT,
            reason TEXT,
            status TEXT DEFAULT 'pending',
            time TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS results_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            result_id INTEGER,
            content TEXT,
            records TEXT,
            action TEXT,
            time TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS learned_errors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            correct TEXT,
            wrong TEXT,
            alt TEXT DEFAULT '',
            result_id INTEGER,
            time TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS personal_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user TEXT,
            name TEXT,
            content TEXT,
            source TEXT DEFAULT '',
            image TEXT DEFAULT '',
            records TEXT DEFAULT '[]',
            original TEXT DEFAULT '',
            time TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    conn.commit()
    # 迁移：旧库补列/补表
    for stmt in [
        "ALTER TABLE drafts ADD COLUMN suspicious TEXT DEFAULT '[]'",
        "ALTER TABLE drafts ADD COLUMN image TEXT DEFAULT ''",
        "ALTER TABLE results ADD COLUMN image TEXT DEFAULT ''",
        "ALTER TABLE results ADD COLUMN author_name TEXT DEFAULT ''",
        "ALTER TABLE accounts ADD COLUMN pass TEXT DEFAULT ''",
        "ALTER TABLE accounts ADD COLUMN uid INTEGER",
        "ALTER TABLE accounts ADD COLUMN hide_signature INTEGER DEFAULT 0",
        "ALTER TABLE accounts ADD COLUMN hide_phone INTEGER DEFAULT 1",
        "ALTER TABLE likes ADD COLUMN count INTEGER DEFAULT 1",
        "ALTER TABLE accounts ADD COLUMN xp INTEGER DEFAULT 0",
        "ALTER TABLE accounts ADD COLUMN last_checkin TEXT DEFAULT ''",
        "ALTER TABLE drafts ADD COLUMN source TEXT DEFAULT ''",
        "ALTER TABLE results ADD COLUMN source TEXT DEFAULT ''",
        "ALTER TABLE results ADD COLUMN status TEXT DEFAULT '待核对'",
        "ALTER TABLE results ADD COLUMN review_status TEXT DEFAULT '待审核'",
        "ALTER TABLE results ADD COLUMN points_awarded INTEGER DEFAULT 0",
        "ALTER TABLE results ADD COLUMN records TEXT DEFAULT '[]'",
        "ALTER TABLE drafts ADD COLUMN records TEXT DEFAULT '[]'",
        "ALTER TABLE results ADD COLUMN original TEXT DEFAULT ''",
        "ALTER TABLE drafts ADD COLUMN original TEXT DEFAULT ''",
        "ALTER TABLE personal_results ADD COLUMN original TEXT DEFAULT ''",
        "ALTER TABLE accounts ADD COLUMN last_login TEXT DEFAULT ''",
        "ALTER TABLE accounts ADD COLUMN banned_until TEXT DEFAULT ''",
        "ALTER TABLE admin_decisions ADD COLUMN new_char TEXT DEFAULT ''",
    ]:
        try:
            c.execute(stmt)
            conn.commit()
        except Exception:
            pass
    # 迁移：把 9 位 UID 改成 5 位（1 开头，按注册顺序重新编号）
    try:
        if c.execute("SELECT COUNT(*) FROM accounts WHERE uid >= 100000000").fetchone()[0] > 0:
            rows = c.execute("SELECT phone FROM accounts ORDER BY uid").fetchall()
            for i, (p,) in enumerate(rows):
                c.execute("UPDATE accounts SET uid=? WHERE phone=?", (10000 + i, p))
            conn.commit()
    except Exception:
        pass
    # 每次启动：确保系统使用指南公告是最新内容（存在则更新，否则插入）
    try:
        row = c.execute("SELECT id FROM announcements WHERE content LIKE ? ORDER BY id DESC LIMIT 1", ("【系统使用指南】%",)).fetchone()
        if row:
            c.execute("UPDATE announcements SET content=? WHERE id=?", (_GUIDE_ANNOUNCEMENT, row[0]))
        else:
            c.execute("INSERT INTO announcements (content, time) VALUES (?,?)",
                      (_GUIDE_ANNOUNCEMENT, datetime.datetime.now().strftime("%Y-%m-%d %H:%M")))
        conn.commit()
    except Exception:
        pass
    conn.close()


# ---------- 形近字库（用于候选修改方案） ----------
# 每个组是一组字形相近的汉字，查询某个字时返回同组的其它字（最多 3 个）
SIMILAR_GROUPS = [
    ["日", "曰", "目", "白", "自", "百", "旦"],
    ["已", "己", "巳", "乙"],
    ["未", "末", "本", "木", "术"],
    ["大", "太", "犬", "夭", "天", "夫", "矢", "失"],
    ["人", "入", "八"],
    ["土", "士", "干", "千", "于", "工"],
    ["王", "玉", "主", "丰"],
    ["刀", "力", "刃"],
    ["口", "中", "山"],
    ["水", "永", "冰"],
    ["田", "由", "甲", "申", "电"],
    ["儿", "几", "凡", "风"],
    ["广", "厂", "户", "尸"],
    ["夕", "歹", "久"],
    ["尤", "龙", "优", "扰", "忧"],
    ["刁", "习"],
    ["勾", "句", "旬"],
    ["勺", "勿", "匆"],
    ["令", "今", "冷"],
    ["治", "冶", "抬", "怡"],
    ["祟", "崇", "岁"],
    ["哀", "衷", "衰", "袁"],
    ["戊", "戌", "戍", "戎"],
    ["鸟", "乌", "岛", "鸣"],
    ["兔", "免", "勉", "晚"],
    ["狼", "狠", "很", "恨"],
    ["酒", "洒", "晒"],
    ["准", "淮", "滩", "难"],
    ["析", "折", "拆", "拓"],
    ["茶", "荼", "荣"],
    ["贪", "贫", "盆"],
    ["见", "贝", "页"],
    ["汗", "汉", "汁"],
    ["波", "破", "坡", "披", "彼"],
    ["杭", "抗", "坑", "航"],
    ["裁", "栽", "载", "戴", "截"],
    ["既", "即", "概", "慨"],
    ["辩", "辨", "辫", "瓣"],
    ["燥", "躁", "操", "澡"],
    ["徙", "徒", "陡"],
    ["买", "卖", "实"],
    ["宫", "官", "宦"],
    ["辛", "幸", "宰"],
    ["卷", "券", "眷", "拳"],
    ["蓝", "篮", "监"],
    ["复", "夏", "处"],
    ["爪", "瓜", "抓", "爬"],
    ["钓", "钩", "均", "钧"],
    ["慕", "幕", "墓", "暮", "摹"],
    ["蓬", "篷", "逢", "缝"],
    ["贷", "货", "贸", "资"],
    ["拨", "拔", "泼"],
    ["悄", "俏", "峭", "梢", "消"],
    ["账", "帐", "胀", "张"],
    ["奖", "桨", "浆", "酱"],
    ["驰", "弛", "池", "施"],
    ["妨", "防", "仿", "访", "纺"],
    ["延", "廷", "建", "健"],
    ["幻", "幼", "约", "纱"],
    ["乖", "乘", "剩"],
]

SIMILAR_MAP = {}
for _group in SIMILAR_GROUPS:
    for _ch in _group:
        SIMILAR_MAP[_ch] = [c for c in _group if c != _ch]


def _detect_vertical(image_bytes):
    """自动判断图片是横排还是竖排：竖排古籍页面通常高明显大于宽（竖长形）。"""
    try:
        img = Image.open(io.BytesIO(image_bytes))
        w, h = img.size
        return h > w * 1.15
    except Exception:
        return False


def baidu_ocr(image_bytes, vertical=False):
    """调用百度通用文字识别并做后处理，返回 (识别文字, 可疑字位置列表, 错误信息)。"""
    cfg = load_config()
    api_key = cfg.get("api_key", "").strip()
    secret_key = cfg.get("secret_key", "").strip()
    if not api_key or not secret_key:
        return None, [], "未配置百度OCR密钥，请在 config.json 里填写 api_key 和 secret_key"

    # 1. 用 API Key / Secret Key 换 access_token
    try:
        r = requests.post(
            "https://aip.baidubce.com/oauth/2.0/token",
            data={
                "grant_type": "client_credentials",
                "client_id": api_key,
                "client_secret": secret_key,
            },
            timeout=15,
        )
        token = r.json().get("access_token")
        if not token:
            return None, [], "获取 access_token 失败：" + json.dumps(r.json(), ensure_ascii=False)
    except Exception as e:
        return None, [], "请求百度服务器失败（网络？）：" + str(e)

    # 2. 调用通用文字识别（默认「含位置高精度版」，config.json 里可改 ocr_type）
    ocr_urls = {
        "general_basic": "https://aip.baidubce.com/rest/2.0/ocr/v1/general_basic",    # 标准版
        "accurate_basic": "https://aip.baidubce.com/rest/2.0/ocr/v1/accurate_basic",  # 高精度版
        "general": "https://aip.baidubce.com/rest/2.0/ocr/v1/general",                # 含位置版
        "accurate": "https://aip.baidubce.com/rest/2.0/ocr/v1/accurate",              # 含位置高精度版
    }
    ocr_type = cfg.get("ocr_type", "accurate").strip()
    ocr_url = ocr_urls.get(ocr_type, ocr_urls["accurate"])
    threshold = float(cfg.get("suspicious_threshold", 0.85))
    try:
        img_b64 = base64.b64encode(image_bytes).decode("utf-8")
        r2 = requests.post(
            ocr_url,
            data={
                "access_token": token,
                "image": img_b64,
                "probability": "true",   # 返回每行置信度，用于计算可疑度
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=30,
        )
        data = r2.json()
        if "error_code" in data:
            return None, [], "百度OCR错误 %s：%s" % (data.get("error_code"), data.get("error_msg"))

        items = data.get("words_result", [])
        if vertical:
            # 竖排：从右往左、从上往下（按每块文字的左上角坐标排序）
            items = sorted(items, key=lambda it: (
                -(it.get("location", {}).get("left", 0)),
                it.get("location", {}).get("top", 0),
            ))

        # 逐行过滤 + 繁转简，并根据置信度标记可疑字
        text_parts = []
        suspicious = []
        pos = 0
        for item in items:
            words = item.get("words", "")
            words = re.sub(r"[^\u3400-\u9fff，。,.]", "", words)
            words = words.replace(",", "，").replace(".", "。")
            words = _cc_t2s.convert(words)
            mn = (item.get("probability") or {}).get("min", 1.0)
            for ch in words:
                if "\u3400" <= ch <= "\u9fff" and mn < threshold:
                    suspicious.append(pos)
                pos += 1
            text_parts.append(words)

        text = "".join(text_parts)
        if not text.strip():
            return None, [], "未能识别出文字，请确认图片清晰、文字可见"
        return text, suspicious, None
    except Exception as e:
        return None, [], "识别请求失败：" + str(e)


# ---------- 千问 OCR（通义千问-VL）+ 大模型上下文分析 ----------
def _qwen_key():
    return load_config().get("qwen_api_key", "").strip()


def _deepseek_key():
    return load_config().get("deepseek_api_key", "").strip()


# ---------- 古籍OCR易错字对照表（供大模型重点参考） ----------
_YICUOZI_ENTRIES = None


def load_yicuoziku():
    """读取「古籍OCR识别易错字」对照表（yicuoziku.json），返回条目列表。"""
    global _YICUOZI_ENTRIES
    if _YICUOZI_ENTRIES is not None:
        return _YICUOZI_ENTRIES
    entries = []
    path = os.path.join(APP_DIR, "yicuoziku.json")
    if not os.path.exists(path):
        # 打包成 exe 时，可能随资源放在 STATIC_DIR
        path = os.path.join(STATIC_DIR, "yicuoziku.json")
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                entries = json.load(f).get("entries", [])
        except Exception:
            entries = []
    _YICUOZI_ENTRIES = entries
    return entries


def yicuoziku_prompt():
    """把易错字对照表转成提示文本（正确字 → OCR易错字（备选字）），并合并数据库里已通过成果学到的纠错。"""
    entries = load_yicuoziku()
    lines = []
    seen = set()
    for e in entries:
        correct = str(e.get("correct", "")).strip()
        wrong = str(e.get("wrong", "")).strip()
        alt = str(e.get("alt", "")).strip()
        if not correct:
            continue
        key = correct + "→" + wrong
        if key in seen:
            continue
        seen.add(key)
        line = correct + " → " + (wrong if wrong else "—")
        if alt:
            line += "（" + alt + "）"
        lines.append(line)
    # 合并数据库里已通过成果学到的纠错（错字→正字），实现易错字库「越用越强」
    try:
        conn = sqlite3.connect(DB_FILE)
        rows = conn.execute(
            "SELECT correct, wrong FROM learned_errors "
            "WHERE correct != '' AND wrong != '' GROUP BY correct, wrong"
        ).fetchall()
        conn.close()
        for correct, wrong in rows:
            correct = str(correct).strip()
            wrong = str(wrong).strip()
            if not correct or not wrong:
                continue
            key = correct + "→" + wrong
            if key in seen:
                continue
            seen.add(key)
            lines.append(correct + " → " + wrong)
    except Exception:
        pass
    return "\n".join(lines) if lines else ""


def qwen_ocr(image_bytes, vertical=False):
    """调用阿里云通义千问-VL 做 OCR，返回 (文字, 错误信息)。未配 key 时返回 (None, 提示)。"""
    key = _qwen_key()
    if not key:
        return None, "未配置千问密钥"
    model = load_config().get("qwen_ocr_model", "qwen-vl-ocr").strip() or "qwen-vl-ocr"
    img_b64 = base64.b64encode(image_bytes).decode("utf-8")
    prompt = "请识别图片中的所有文字，按原文顺序输出，只输出文字本身，不要添加任何解释。"
    if vertical:
        prompt = "这是一张竖排古籍图片，请从右到左、从上到下识别所有文字，只输出文字本身，不要添加任何解释。"
    payload = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + img_b64}},
                {"type": "text", "text": prompt},
            ],
        }],
    }
    try:
        r = requests.post(
            "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            json=payload,
            timeout=60,
        )
        data = r.json()
        if "choices" not in data or not data["choices"]:
            return None, "千问OCR错误：" + json.dumps(data, ensure_ascii=False)
        content = data["choices"][0]["message"]["content"]
        text = re.sub(r"[^\u3400-\u9fff，。,.]", "", content)
        text = _cc_t2s.convert(text)
        if not text.strip():
            return None, "千问OCR未识别出文字"
        return text, None
    except Exception as e:
        return None, "千问OCR请求失败：" + str(e)


def _find_unused(text, ch, used):
    """在 text 里按出现顺序找字符 ch 的某个未占用位置，返回下标或 None。"""
    start = 0
    while True:
        idx = text.find(ch, start)
        if idx == -1:
            return None
        if idx not in used:
            return idx
        start = idx + 1


def _locate_wrongs(text, items):
    """把大模型输出的「错字-正字」对定位到 text 的真实下标，不信任模型给的位置数字。"""
    positions = []
    cands = {}
    used = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        wrong = str(item.get("wrong", "")).strip()
        correct = str(item.get("correct", "")).strip()
        if len(wrong) != 1 or len(correct) != 1:
            continue
        if not ("\u3400" <= wrong <= "\u9fff") or not ("\u3400" <= correct <= "\u9fff"):
            continue
        if wrong == correct:
            continue
        idx = _find_unused(text, wrong, used)
        if idx is None:
            continue
        used.add(idx)
        positions.append(idx)
        cands.setdefault(idx, []).append(correct)
    return positions, cands


def _llm_provider(text, key, model, url, system, user):
    """通用：调用一个大模型做纠错判断（要求返回 [{wrong, correct}] 错字-正字对），解析成 (positions, cands)。"""
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": 0.1,
    }
    try:
        r = requests.post(
            url,
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            json=payload,
            timeout=60,
        )
        data = r.json()
        if "choices" not in data or not data["choices"]:
            return [], {}
        content = data["choices"][0]["message"]["content"]
        m = re.search(r"\[.*\]", content, re.DOTALL)
        if not m:
            return [], {}
        arr = json.loads(m.group(0))
        # 关键：不再信任模型给的 pos，改用「错字内容」在原文中定位真实下标
        return _locate_wrongs(text, arr)
    except Exception:
        return [], {}


def _llm_providers():
    """已配置的大模型列表 [(key, model, url), ...]，DeepSeek + 千问。"""
    providers = []
    dk = _deepseek_key()
    if dk:
        providers.append((dk, load_config().get("deepseek_model", "deepseek-chat").strip() or "deepseek-chat",
                          "https://api.deepseek.com/chat/completions"))
    qk = _qwen_key()
    if qk:
        providers.append((qk, load_config().get("qwen_llm_model", "qwen-plus").strip() or "qwen-plus",
                          "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"))
    return providers


def _run_llm_engines(text, system, user):
    """并行跑 DeepSeek + 千问两个大模型，合并结果（并集）。未配置的引擎自动跳过。"""
    providers = _llm_providers()
    if not providers:
        return [], {}
    positions = []
    cands = {}
    if len(providers) == 1:
        key, model, url = providers[0]
        positions, cands = _llm_provider(text, key, model, url, system, user)
    else:
        # 两个模型并行，各自超时互不影响
        with ThreadPoolExecutor(max_workers=len(providers)) as ex:
            futures = [ex.submit(_llm_provider, text, k, m, u, system, user) for (k, m, u) in providers]
            for fut in futures:
                p2, c2 = fut.result()
                for p in p2:
                    if p not in positions:
                        positions.append(p)
                for p, cs in c2.items():
                    bucket = cands.setdefault(p, [])
                    for c in cs:
                        if c not in bucket:
                            bucket.append(c)
    return positions, cands


def _analyze_system_prompt():
    """全文本纠错的 system 提示词（含易错字对照表）。"""
    system = "你是古籍文本校对专家，擅长发现古籍中的错别字。"
    _table = yicuoziku_prompt()
    if _table:
        system += (
            "\n\n下面是「古籍OCR识别易错字」对照表，每行格式为「正确字 → OCR易错字（备选字）」，"
            "这些字容易被OCR识别错，请重点参考：\n" + _table +
            "\n\n判断规则：若文本中出现表中的「OCR易错字」或「备选字」，请结合上下文重点分析该处是否应替换为对应的「正确字」；"
            "确认需要替换时才给出正确字，若认为确实无需替换，则不要标出该处。"
        )
    return system


def llm_analyze(text):
    """上下文分析：DeepSeek + 千问两个大模型并行判断，合并结果（并集）。"""
    if not text:
        return [], {}
    system = _analyze_system_prompt()
    user = (
        "下面是一段古籍文本，请找出其中可能是错字（识别或抄写错误）的字，并给出正确的字。\n"
        "文本：\n" + text + "\n\n"
        "只返回一个 JSON 数组，不要输出任何其他文字。格式：\n"
        '[{"wrong": "平", "correct": "乎"}, {"wrong": "药", "correct": "乐"}]\n'
        "wrong 是文本里那个可能是错字的字（原样照抄文本里的那个字，一个汉字），correct 是你认为正确的字（一个汉字）。\n"
        "不要输出位置下标，只输出错字本身和正确的字。\n"
        "如果没有发现错字，返回 []。"
    )
    return _run_llm_engines(text, system, user)


def verify_confusion(text, positions):
    """易混字二次重点判断：让大模型逐个确认该字在语境下是否通顺，只有确认用错才返回（不盲目一票否决）。"""
    if not text or not positions:
        return [], {}
    # 列出需要判断的易混字本身（按原文内容，而非位置下标，避免位置错乱）
    chars = []
    for p in positions:
        if 0 <= p < len(text) and text[p] not in chars:
            chars.append(text[p])
    if not chars:
        return [], {}
    char_str = "、".join(chars)
    system = "你是古籍文本校对专家，擅长结合上下文判断用字是否准确、语义是否通顺。"
    user = (
        "下面是一段古籍文本，其中有几个「形近易混字」，请你逐个判断："
        "这个字在当前语境下语义是否通顺、合情合理。\n\n"
        "文本：\n" + text + "\n\n"
        "需要重点判断的易混字：" + char_str + "\n\n"
        "判断规则：如果某个字在语境下确实用错了，给出正确的字；"
        "如果它在语境下是合理的（即使它本身是个形近字，但意思通顺），就不要标出它。\n\n"
        "只返回一个 JSON 数组，不要输出任何其他文字，格式：\n"
        '[{"wrong": "温", "correct": "愠"}]\n'
        "wrong 是文本里那个用错的字（原样照抄，一个汉字），correct 是你认为正确的字（一个汉字）。\n"
        "不要输出位置下标。如果所有字都合理，返回 []。"
    )
    return _run_llm_engines(text, system, user)


def llm_source_search(text):
    """用 DeepSeek 检索 OCR 文本的出处与原文，返回 (source, original, error)。"""
    if not text or not text.strip():
        return "", "", "文本为空"
    key = _deepseek_key()
    if not key:
        return "", "", "未配置 DeepSeek 密钥"
    model = load_config().get("deepseek_model", "deepseek-chat").strip() or "deepseek-chat"
    system = "你是古籍文献专家，擅长根据片段判断古籍出处并还原原文。"
    user = (
        "下面是一段 OCR 识别出的古籍文本片段，请帮我判断它的出处并还原原文。\n\n"
        "识别文本：\n" + text + "\n\n"
        "请完成两件事：\n"
        "1. 判断这段文字出自哪部古籍、哪一篇文章，给出书名、篇名、作者。\n"
        "2. 给出该处的原文（尽量还原完整段落，纠正 OCR 可能识别错的字）。\n\n"
        "只返回一个 JSON 对象，不要输出其他文字，格式：\n"
        '{"source": "书名·篇名，作者", "original": "完整原文段落"}\n'
        "若无法确定出处，source 填「未能确定出处」，original 填你根据上下文推测的最可能原文。"
    )
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": 0.2,
    }
    try:
        r = requests.post(
            "https://api.deepseek.com/chat/completions",
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            json=payload,
            timeout=60,
        )
        data = r.json()
        if "choices" not in data or not data["choices"]:
            return "", "", "模型未返回结果"
        content = data["choices"][0]["message"]["content"]
        m = re.search(r"\{.*\}", content, re.DOTALL)
        if m:
            obj = json.loads(m.group(0))
            source = str(obj.get("source", "")).strip()
            original = str(obj.get("original", "")).strip()
            return source, original, None
        return "", content.strip(), None
    except Exception as e:
        return "", "", "检索失败：" + str(e)


def llm_punctuate(text):
    """用 DeepSeek 给无标点文本断句，返回 (标点后文本, 错误信息)。"""
    key = _deepseek_key()
    if not key:
        return "", "未配置 DeepSeek 密钥"
    model = load_config().get("deepseek_model", "deepseek-chat").strip() or "deepseek-chat"
    system = "你是古籍文本断句专家，擅长给文言文加上正确的标点。"
    user = (
        "下面是一段没有标点的古籍文本，请给它加上正确的标点（逗号、句号、冒号等）。\n"
        "只输出加好标点的文本本身，不要任何解释。\n"
        "文本：\n" + text
    )
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": 0.1,
    }
    try:
        r = requests.post(
            "https://api.deepseek.com/chat/completions",
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            json=payload,
            timeout=60,
        )
        data = r.json()
        if "choices" not in data or not data["choices"]:
            return "", "DeepSeek 标点失败：" + json.dumps(data, ensure_ascii=False)
        content = data["choices"][0]["message"]["content"].strip()
        content = re.sub(r"[^\u3400-\u9fff，。：；？！、]", "", content)
        if not content:
            return "", "DeepSeek 未返回有效标点结果"
        return content, None
    except Exception as e:
        return "", "DeepSeek 标点请求失败：" + str(e)


def llm_review_punctuation(text):
    """用千问复核标点：让千问输出修正后的文本，再与原文本比对找出错误标点位置。"""
    key = _qwen_key()
    if not key:
        return [], {}
    model = load_config().get("qwen_llm_model", "qwen-plus").strip() or "qwen-plus"
    system = "你是古籍文本标点校对专家。"
    user = (
        "下面是一段已经加好标点的古籍文本。请检查标点是否正确，如果标点有错误（逗号应为句号、句号应为逗号等），请改正。\n"
        "只输出改正后的完整文本本身，不要任何解释；如果标点全部正确，原样输出。\n"
        "文本：\n" + text
    )
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": 0.1,
    }
    try:
        r = requests.post(
            "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            json=payload,
            timeout=60,
        )
        data = r.json()
        if "choices" not in data or not data["choices"]:
            return [], {}
        corrected = data["choices"][0]["message"]["content"].strip()
        corrected = re.sub(r"[^\u3400-\u9fff，。：；？！、]", "", corrected)
        if not corrected:
            return [], {}
        # 用 difflib 比对原文本与修正文本，找出标点差异
        positions = []
        cands = {}
        punct_set = "，。：；？！、"
        sm = difflib.SequenceMatcher(None, text, corrected)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "replace":
                for i in range(i1, i2):
                    if text[i] in punct_set:
                        positions.append(i)
                        j = j1 + (i - i1)
                        if j < j2 and corrected[j] in punct_set:
                            cands.setdefault(i, []).append(corrected[j])
            elif tag == "delete":
                for i in range(i1, i2):
                    if text[i] in punct_set:
                        positions.append(i)
        return positions, cands
    except Exception:
        return [], {}


def _diff_positions(base, other):
    """用 difflib 对齐 base 和 other，返回 base 中与 other 不一致的位置及候选字。"""
    positions = []
    cands = {}
    if not other:
        return positions, cands
    sm = difflib.SequenceMatcher(None, base, other)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "replace":
            for i in range(i1, i2):
                positions.append(i)
                j = j1 + (i - i1)
                if j < j2:
                    ch = other[j]
                    if ch not in cands.setdefault(i, []):
                        cands[i].append(ch)
        elif tag == "delete":
            for i in range(i1, i2):
                positions.append(i)
    return positions, cands


def _dedupe(seq):
    seen = set()
    out = []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _finalize(text, suspicious, candidates, only_from=0):
    """清理可疑字：只保留汉字位置、候选去重、最多3个、补形近字。only_from 表示只处理 >= 该位置的字。"""
    n = len(text)
    clean = []
    result = {}
    for p in sorted(suspicious):
        if p < only_from or p < 0 or p >= n:
            continue
        ch = text[p]
        if not ("\u3400" <= ch <= "\u9fff"):
            continue
        clean.append(p)
        cds = _dedupe(candidates.get(p, []))
        cds = [c for c in cds if c != ch and len(c) == 1]
        cds += [c for c in SIMILAR_MAP.get(ch, []) if c not in cds]
        result[p] = cds[:3]
    return clean, result


def combine_ocr(submitted_text, baidu_text, baidu_susp, qwen_text):
    """综合用户文本 / 百度OCR / 千问OCR / LLM，返回 (final_text, suspicious, candidates, ocr_suspicious, ocr_candidates)。"""
    ocr_suspicious = set()   # 仅来自图像识别（比对 + 置信度），不含 LLM
    ocr_candidates = {}

    if submitted_text:
        # 情况一：用户提交了文本，以其为准，比对两个 OCR 找差异
        final_text = submitted_text
        for ocr_text in (baidu_text, qwen_text):
            if not ocr_text:
                continue
            pos, cds = _diff_positions(final_text, ocr_text)
            ocr_suspicious.update(pos)
            for p, cl in cds.items():
                ocr_candidates.setdefault(p, []).extend(cl)
    else:
        # 情况二：未提交文本，以百度为主、千问比对，再叠加百度置信度可疑字
        final_text = baidu_text or qwen_text or ""
        ocr_suspicious.update(baidu_susp or [])
        if baidu_text and qwen_text:
            pos, cds = _diff_positions(baidu_text, qwen_text)
            ocr_suspicious.update(pos)
            for p, cl in cds.items():
                ocr_candidates.setdefault(p, []).extend(cl)
        # 易混字二次确认：OCR 已一致的形近易混字，交给大模型单独判断语境语义（不盲目一票否决）
        confusion_pos = [i for i, ch in enumerate(final_text)
                         if i not in ocr_suspicious and ch in SIMILAR_MAP]
        if confusion_pos:
            vpos, vcds = verify_confusion(final_text, confusion_pos)
            ocr_suspicious.update(vpos)
            for p, cl in vcds.items():
                ocr_candidates.setdefault(p, []).extend(cl)

    # 大模型上下文分析
    llm_pos, llm_cds = llm_analyze(final_text)

    # 综合：OCR 图像识别 + LLM 上下文
    suspicious = set(ocr_suspicious) | set(llm_pos)
    candidates = {}
    for p, cl in ocr_candidates.items():
        candidates.setdefault(p, []).extend(cl)
    for p, cl in llm_cds.items():
        candidates.setdefault(p, []).extend(cl)

    # 清理：只保留汉字位置、候选去重、最多3个、补形近字
    clean_suspicious, result_candidates = _finalize(final_text, suspicious, candidates)
    clean_ocr, result_ocr_candidates = _finalize(final_text, ocr_suspicious, ocr_candidates)
    return final_text, clean_suspicious, result_candidates, clean_ocr, result_ocr_candidates


# 文言断句虚词（规则断句，非真正 AI）
_SENTENCE_END = "也矣乎焉哉耳耶欤邪夫"      # 句末语气词 -> 后加句号
_PAUSE_BEFORE = "而以则故且乃然虽若盖惟斯此其是今"  # 这些字前加逗号


def punctuate_text(text):
    """规则断句：在句末语气词后加句号、连词前加逗号。返回断句后的文本。"""
    out = []
    for i, ch in enumerate(text):
        if ch in _PAUSE_BEFORE and out and out[-1] not in "，。：；":
            out.append("，")
        out.append(ch)
        if ch in _SENTENCE_END and (i == len(text) - 1 or text[i + 1] not in "，。：；"):
            out.append("。")
    return "".join(out)


# ============================================================
# 接口层（业务 API，全部以 /api/ 开头）
# ============================================================


# ---------- 认证：注册 / 登录 ----------
@app.route("/api/health")
def api_health():
    return jsonify({"success": True, "message": "后端运行正常"})


@app.route("/api/register", methods=["POST"])
def api_register():
    """注册：后端校验密码并生成强哈希，签发用户 token。"""
    if rate_limited("register:" + (request.remote_addr or "ip"), 10, 300):
        return jsonify({"success": False, "error": "请求过于频繁，请稍后再试"}), 429
    data = request.get_json(silent=True) or {}
    phone = data.get("phone", "")
    password = data.get("password", "")
    if not re.match(r"^1[3-9]\d{9}$", phone):
        return jsonify({"success": False, "error": "手机号格式不正确"}), 400
    if len(password) < 6 or not re.search(r"[A-Za-z]", password) or not re.search(r"\d", password):
        return jsonify({"success": False, "error": "密码至少 6 位且需同时含字母和数字"}), 400
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    if c.execute("SELECT 1 FROM accounts WHERE phone=?", (phone,)).fetchone():
        conn.close()
        return jsonify({"success": False, "error": "该手机号已注册，请直接登录"}), 409
    uid = _assign_uid(c, phone)
    c.execute("INSERT OR REPLACE INTO accounts (phone, uid, pass, nickname, signature, avatar, hide_signature, hide_phone) VALUES (?,?,?,?,?,?,?,?)",
              (phone, uid, generate_password_hash(password), "", "", "", 0, 1))
    conn.commit()
    conn.close()
    token = make_token({"phone": phone, "role": "user"})
    return jsonify({"success": True, "uid": uid, "token": token,
                    "account": {"phone": phone, "uid": uid, "nickname": "", "signature": "", "avatar": ""}})


@app.route("/api/login", methods=["POST"])
def api_login():
    """登录：后端校验密码（强哈希，旧 djb2 自动迁移），签发用户 token。"""
    if rate_limited("login:" + (request.remote_addr or "ip"), 10, 60):
        return jsonify({"success": False, "error": "请求过于频繁，请稍后再试"}), 429
    data = request.get_json(silent=True) or {}
    phone = data.get("phone", "")
    password = data.get("password", "")
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    row = c.execute("SELECT phone, uid, nickname, signature, avatar, pass FROM accounts WHERE phone=?", (phone,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"success": False, "error": "该手机号未注册"}), 404
    stored = row["pass"] or ""
    ok = False
    if stored.startswith("pbkdf2:") or stored.startswith("scrypt:"):
        ok = check_password_hash(stored, password)
    elif stored.startswith("h") and len(stored) <= 9:
        # 旧版 djb2 哈希：验证通过后自动升级为强哈希
        ok = (stored == _legacy_djb2(password))
        if ok:
            c.execute("UPDATE accounts SET pass=? WHERE phone=?", (generate_password_hash(password), phone))
            conn.commit()
    if not ok:
        conn.close()
        return jsonify({"success": False, "error": "密码错误"}), 401
    d = dict(row)
    d.pop("pass", None)
    _apply_login_penalty(conn, phone)  # 先按旧的 last_login 检查管理员不活跃扣分
    c.execute("UPDATE accounts SET last_login=? WHERE phone=?", (_today(), phone))
    conn.commit()
    conn.close()
    d["token"] = make_token({"phone": phone, "role": "user"})
    return jsonify({"success": True, "account": d})




# ---------- 识别：OCR / 上下文分析 / 断句 / 出处检索 ----------
@app.route("/api/ocr", methods=["POST"])
@require_user
def api_ocr():
    # 节流：防止刷爆付费 OCR 额度
    if rate_limited("ocr:" + (current_phone() or "anon"), 10, 60):
        return jsonify({"success": False, "error": "请求过于频繁，请稍后再试"}), 429
    files = request.files.getlist("images")
    if not files and "image" in request.files:
        files = [request.files["image"]]
    if not files:
        return jsonify({"success": False, "error": "未收到图片文件"}), 400
    if len(files) > 6:
        return jsonify({"success": False, "error": "最多上传6张图片"}), 400
    # 自动判断横排/竖排（用第一张图的宽高比：竖排古籍页面通常高>宽）
    vertical = False
    if files:
        try:
            first_bytes = files[0].read()
            files[0].seek(0)
            vertical = _detect_vertical(first_bytes)
        except Exception:
            vertical = False
    submitted_text = (request.form.get("submitted_text") or "").strip()

    # 逐张识别并按顺序拼接（百度 + 千问双 OCR）
    baidu_parts = []
    baidu_susp_all = []
    qwen_parts = []
    offset = 0
    for f in files:
        image_bytes = f.read()
        if not image_bytes:
            continue
        bt, bs, _be = baidu_ocr(image_bytes, vertical=vertical)
        qt, _qe = qwen_ocr(image_bytes, vertical=vertical)
        if bt:
            baidu_parts.append(bt)
            baidu_susp_all.extend([p + offset for p in (bs or [])])
            offset += len(bt)
        if qt:
            qwen_parts.append(qt)

    baidu_text = "".join(baidu_parts)
    qwen_text = "".join(qwen_parts)

    # 两个 OCR 都没识别出文字才报错
    if not baidu_text and not qwen_text:
        return jsonify({"success": False, "error": "未能识别出文字，请确认图片清晰"}), 500

    # 综合：确定最终文本、可疑字位置、候选字（OCR 图像识别与 LLM 分开返回，便于动态更新时保留图像识别结果）
    final_text, suspicious, candidates, ocr_suspicious, ocr_candidates = combine_ocr(
        submitted_text=submitted_text,
        baidu_text=baidu_text,
        baidu_susp=baidu_susp_all,
        qwen_text=qwen_text,
    )

    if not final_text:
        return jsonify({"success": False, "error": "未能识别出文字，请确认图片清晰"}), 500

    return jsonify({
        "success": True,
        "text": final_text,
        "suspicious": suspicious,
        "candidates": candidates,
        "ocr_suspicious": ocr_suspicious,
        "ocr_candidates": ocr_candidates,
        "baidu_text": baidu_text or "",
        "qwen_text": qwen_text or "",
    })


@app.route("/api/analyze", methods=["POST"])
@require_user
def api_analyze():
    """用户对某字作出判断后，重新分析全文，更新所有未操作的字（排除用户已判断的位置）。"""
    data = request.get_json(silent=True) or {}
    text = data.get("text", "")
    exclude = data.get("exclude", [])
    if not text:
        return jsonify({"success": False, "error": "缺少 text 参数"}), 400
    exclude_set = set()
    for p in exclude:
        try:
            exclude_set.add(int(p))
        except (TypeError, ValueError):
            pass
    pos, cands = llm_analyze(text)
    pos = [p for p in pos if p not in exclude_set]
    cands = {p: cl for p, cl in cands.items() if p not in exclude_set}
    suspicious, candidates = _finalize(text, set(pos), cands)
    return jsonify({"success": True, "suspicious": suspicious, "candidates": candidates})


@app.route("/api/punctuate_llm", methods=["POST"])
@require_user
def api_punctuate_llm():
    if rate_limited("punct:" + (current_phone() or "anon"), 10, 60):
        return jsonify({"success": False, "error": "请求过于频繁，请稍后再试"}), 429
    """自动标点：DeepSeek 断句 + 千问复核，返回标点后文本 + 可疑标点位置。"""
    data = request.get_json(silent=True) or {}
    text = data.get("text", "")
    if not text:
        return jsonify({"success": False, "error": "缺少 text 参数"}), 400
    punctuated, err = llm_punctuate(text)
    if err:
        return jsonify({"success": False, "error": err}), 500
    punct_suspicious, punct_candidates = llm_review_punctuation(punctuated)
    return jsonify({
        "success": True,
        "text": punctuated,
        "suspicious": punct_suspicious,
        "candidates": punct_candidates,
    })


@app.route("/api/source_search", methods=["POST"])
@require_user
def api_source_search():
    """OCR 识别后检索原文出处与原文（DeepSeek）。"""
    if rate_limited("srcsearch:" + (current_phone() or "anon"), 10, 60):
        return jsonify({"success": False, "error": "请求过于频繁，请稍后再试"}), 429
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"success": False, "error": "缺少 text 参数"}), 400
    if len(text) > 2000:
        text = text[:2000]
    source, original, err = llm_source_search(text)
    if err:
        return jsonify({"success": False, "error": err}), 500
    return jsonify({"success": True, "source": source, "original": original})


@app.route("/api/punctuate", methods=["POST"])
def api_punctuate():
    data = request.get_json(silent=True) or {}
    text = data.get("text", "")
    if not text:
        return jsonify({"success": False, "error": "缺少 text 参数"}), 400
    result = punctuate_text(text)
    return jsonify({"success": True, "text": result})


@app.route("/api/similar")
def api_similar():
    ch = request.args.get("char", "")
    if not ch:
        return jsonify({"success": False, "error": "缺少 char 参数"}), 400
    candidates = SIMILAR_MAP.get(ch, [])[:3]
    return jsonify({"success": True, "char": ch, "candidates": candidates})


# ---------- 修改记录 ----------
@app.route("/api/records", methods=["POST"])
@require_user
def api_records_add():
    data = request.get_json(silent=True) or {}
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "INSERT INTO records (user, title, op, wrong, correct, desc, time) VALUES (?,?,?,?,?,?,?)",
        (
            current_phone(),   # 强制用登录用户，禁止伪造他人记录
            data.get("title", ""),
            data.get("op", ""),
            data.get("wrong", ""),
            data.get("correct", ""),
            data.get("desc", ""),
            data.get("time", ""),
        ),
    )
    row_id = c.lastrowid
    conn.commit()
    conn.close()
    return jsonify({"success": True, "id": row_id})


@app.route("/api/records", methods=["GET"])
@require_user
def api_records_list():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    if _is_sys_admin(current_phone()):
        rows = c.execute("SELECT * FROM records ORDER BY id DESC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["user"] = _mask_phone(d.get("user", ""))  # 管理员看全部也脱敏
            out.append(d)
        conn.close()
        return jsonify({"success": True, "records": out})
    # 普通用户只能看自己的记录
    rows = c.execute("SELECT * FROM records WHERE user=? ORDER BY id DESC", (current_phone(),)).fetchall()
    conn.close()
    return jsonify({"success": True, "records": [dict(r) for r in rows]})


@app.route("/api/records/<int:rid>", methods=["DELETE"])
@require_user
def api_records_delete(rid):
    """删除修改记录：普通用户删自己的，管理员删任意。"""
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    if _is_sys_admin(current_phone()):
        c.execute("DELETE FROM records WHERE id=?", (rid,))
    else:
        c.execute("DELETE FROM records WHERE id=? AND user=?", (rid, current_phone()))
    conn.commit()
    conn.close()
    return jsonify({"success": True})


@app.route("/api/convert", methods=["POST"])
def api_convert():
    data = request.get_json(silent=True) or {}
    text = data.get("text", "")
    direction = data.get("direction", "t2s")
    if direction == "s2t":
        return jsonify({"success": True, "text": _cc_s2t.convert(text)})
    return jsonify({"success": True, "text": _cc_t2s.convert(text)})


# ---------- 草稿箱 ----------
@app.route("/api/drafts", methods=["POST"])
@require_user
def api_drafts_add():
    data = request.get_json(silent=True) or {}
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("INSERT INTO drafts (user, name, content, suspicious, image, source, time, records, original) VALUES (?,?,?,?,?,?,?,?,?)",
              (current_phone(), data.get("name", ""), data.get("content", ""),
               data.get("suspicious", "[]"), data.get("image", ""), data.get("source", ""), data.get("time", ""),
               data.get("records", "[]"), data.get("original", "")))
    row_id = c.lastrowid
    bonus = _daily_workbench_bonus(conn, current_phone())
    conn.commit()
    conn.close()
    return jsonify({"success": True, "id": row_id, "bonus": bonus})


@app.route("/api/drafts", methods=["GET"])
@require_user
def api_drafts_list():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    rows = c.execute("SELECT * FROM drafts WHERE user=? ORDER BY id DESC", (current_phone(),)).fetchall()
    conn.close()
    return jsonify({"success": True, "drafts": [dict(r) for r in rows]})


@app.route("/api/drafts/<int:did>", methods=["DELETE"])
@require_user
def api_drafts_delete(did):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("DELETE FROM drafts WHERE id=? AND user=?", (did, current_phone()))
    conn.commit()
    conn.close()
    return jsonify({"success": True})


@app.route("/api/drafts/<int:did>/submit", methods=["POST"])
@require_user
def api_drafts_submit(did):
    """把草稿提交到成果库（转成待审核成果），可选同时保存到个人成果库，成功后删除草稿。"""
    data = request.get_json(silent=True) or {}
    also_personal = bool(data.get("also_personal"))
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    row = c.execute(
        "SELECT user, name, content, image, source, time, records, original FROM drafts WHERE id=? AND user=?",
        (did, current_phone())).fetchone()
    if not row:
        conn.close()
        return jsonify({"success": False, "error": "草稿不存在"}), 404
    user, name, content, image, source, time_, records, original = row
    nick = c.execute("SELECT nickname FROM accounts WHERE phone=?", (user,)).fetchone()
    author_name = (nick[0] if nick and nick[0] else "")
    c.execute(
        "INSERT INTO results (user, author_name, name, content, image, source, time, status, review_status, records, original) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (user, author_name, name, content, image, source, time_, "已核对", "待审核", records or "[]", original or ""))
    new_id = c.lastrowid
    if also_personal:
        c.execute("INSERT INTO personal_results (user, name, content, source, image, records, original, time) VALUES (?,?,?,?,?,?,?,?)",
                  (user, name, content, source, image, records or "[]", original or "", time_))
    c.execute("DELETE FROM drafts WHERE id=? AND user=?", (did, user))
    conn.commit()
    conn.close()
    return jsonify({"success": True, "id": new_id, "review_status": "待审核", "also_personal": also_personal})


# ---------- 个人成果库（仅自己可见的成品归档） ----------
@app.route("/api/personal", methods=["POST"])
@require_user
def api_personal_add():
    data = request.get_json(silent=True) or {}
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("INSERT INTO personal_results (user, name, content, source, image, records, original, time) VALUES (?,?,?,?,?,?,?,?)",
              (current_phone(), data.get("name", ""), data.get("content", ""), data.get("source", ""),
               data.get("image", ""), data.get("records", "[]"), data.get("original", ""), data.get("time", "")))
    row_id = c.lastrowid
    bonus = _daily_workbench_bonus(conn, current_phone())
    conn.commit()
    conn.close()
    return jsonify({"success": True, "id": row_id, "bonus": bonus})


@app.route("/api/personal", methods=["GET"])
@require_user
def api_personal_list():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    rows = c.execute("SELECT * FROM personal_results WHERE user=? ORDER BY id DESC", (current_phone(),)).fetchall()
    conn.close()
    return jsonify({"success": True, "personal": [dict(r) for r in rows]})


@app.route("/api/personal/<int:pid>", methods=["DELETE"])
@require_user
def api_personal_delete(pid):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("DELETE FROM personal_results WHERE id=? AND user=?", (pid, current_phone()))
    conn.commit()
    conn.close()
    return jsonify({"success": True})


@app.route("/api/drafts/<int:did>/export", methods=["POST"])
@require_user
def api_drafts_export(did):
    """把草稿导出到个人成果库（成品归档），成功后删除草稿。"""
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    row = c.execute(
        "SELECT user, name, content, source, image, records, original, time FROM drafts WHERE id=? AND user=?",
        (did, current_phone())).fetchone()
    if not row:
        conn.close()
        return jsonify({"success": False, "error": "草稿不存在"}), 404
    user, name, content, source, image, records, original, time_ = row
    c.execute("INSERT INTO personal_results (user, name, content, source, image, records, original, time) VALUES (?,?,?,?,?,?,?,?)",
              (user, name, content, source, image, records or "[]", original or "", time_))
    new_id = c.lastrowid
    c.execute("DELETE FROM drafts WHERE id=? AND user=?", (did, user))
    conn.commit()
    conn.close()
    return jsonify({"success": True, "id": new_id})


# ---------- 成果库（提交 / 列表 / 详情 / 审核） ----------
@app.route("/api/results", methods=["POST"])
@require_user
def api_results_add():
    data = request.get_json(silent=True) or {}
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "INSERT INTO results (user, author_name, name, content, image, source, time, status, review_status, records, original) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (current_phone(), data.get("author_name", ""), data.get("name", ""), data.get("content", ""),
         data.get("image", ""), data.get("source", ""), data.get("time", ""),
         data.get("status", "待核对"), "待审核", data.get("records", "[]"), data.get("original", "")))
    row_id = c.lastrowid
    _snapshot_result(conn, row_id, "create")
    bonus = _daily_workbench_bonus(conn, current_phone())
    conn.commit()
    conn.close()
    return jsonify({"success": True, "id": row_id, "review_status": "待审核", "bonus": bonus})


@app.route("/api/results", methods=["GET"])
def api_results_list():
    user = request.args.get("user", "")
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    # 成果库只显示「已通过」的公开成果；作者本人额外可见自己的待审核/驳回记录（管理员看待审核的走审核中心）
    where_clause = "WHERE (r.review_status = '已通过' OR r.user = ?)"
    args = (user, user, user)
    rows = c.execute("""
        SELECT r.id, r.name, r.content, r.source, r.time, r.author_name, r.status, r.review_status,
            a.uid AS author_uid,
            (r.image IS NOT NULL AND r.image != '') AS has_image,
            (SELECT COALESCE(SUM(l.count),0) FROM likes l WHERE l.result_id = r.id) AS likes,
            EXISTS(SELECT 1 FROM likes l WHERE l.result_id = r.id AND l.user = ?) AS liked,
            (r.user = ?) AS is_mine
        FROM results r LEFT JOIN accounts a ON a.phone = r.user
        """ + where_clause + """
        ORDER BY r.id DESC
    """, args).fetchall()
    conn.close()
    return jsonify({"success": True, "results": [dict(r) for r in rows]})


@app.route("/api/results/<int:rid>", methods=["GET"])
def api_results_detail(rid):
    user = request.args.get("user", "")
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    # 只有「已通过」的成果公开；待审核/驳回仅作者本人或管理员可见
    rrow = c.execute("SELECT user, review_status FROM results WHERE id=?", (rid,)).fetchone()
    if not rrow:
        conn.close()
        return jsonify({"success": False, "error": "成果不存在"}), 404
    is_owner = (rrow["user"] == user)
    is_admin = bool(user) and _is_admin(conn, user)
    if rrow["review_status"] != "已通过" and not is_owner and not is_admin:
        conn.close()
        return jsonify({"success": False, "error": "成果待审核或未公开"}), 403
    row = c.execute("""
        SELECT r.id, r.name, r.content, r.image, r.source, r.time, r.author_name, r.status,
            a.uid AS author_uid,
            (SELECT COALESCE(SUM(l.count),0) FROM likes l WHERE l.result_id = r.id) AS likes,
            (r.user = ?) AS is_mine
        FROM results r LEFT JOIN accounts a ON a.phone = r.user
        WHERE r.id = ?
    """, (user, rid)).fetchone()
    conn.close()
    if not row:
        return jsonify({"success": False, "error": "成果不存在"}), 404
    return jsonify({"success": True, "result": dict(row)})


@app.route("/api/results/<int:rid>/status", methods=["POST"])
@require_user
def api_results_status(rid):
    data = request.get_json(silent=True) or {}
    status = data.get("status", "")
    if status not in ("待核对", "已核对"):
        return jsonify({"success": False, "error": "无效状态"}), 400
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    row = c.execute("SELECT user FROM results WHERE id=?", (rid,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"success": False, "error": "成果不存在"}), 404
    is_owner = (row[0] == current_phone())
    if not is_owner:
        conn.close()
        return jsonify({"success": False, "error": "无权限修改他人成果"}), 403
    c.execute("UPDATE results SET status=? WHERE id=?", (status, rid))
    conn.commit()
    conn.close()
    return jsonify({"success": True, "status": status})


@app.route("/api/results/<int:rid>/review", methods=["POST"])
@require_user
def api_results_review(rid):
    """管理员审核成果提交：approve（通过，发字数积分 + 丰富易错字库）/ reject（驳回）。"""
    data = request.get_json(silent=True) or {}
    decision = data.get("decision", "")
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    if not _is_admin(conn, current_phone()):
        conn.close()
        return jsonify({"success": False, "error": "无管理员权限"}), 403
    row = c.execute("SELECT * FROM results WHERE id=?", (rid,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"success": False, "error": "成果不存在"}), 404
    if decision == "approve":
        c.execute("UPDATE results SET review_status='已通过' WHERE id=?", (rid,))
        if not row["points_awarded"]:
            content = row["content"] or ""
            c.execute("UPDATE results SET points_awarded=1 WHERE id=?", (rid,))
            _add_points(conn, row["user"], len(content))
        _extract_learned_errors(conn, rid, row["records"])
    elif decision == "reject":
        c.execute("UPDATE results SET review_status='已驳回' WHERE id=?", (rid,))
    else:
        conn.close()
        return jsonify({"success": False, "error": "无效决定"}), 400
    conn.commit()
    conn.close()
    return jsonify({"success": True, "review_status": "已通过" if decision == "approve" else "已驳回"})


# ---------- 质疑 / 赞同 ----------
@app.route("/api/votes", methods=["POST"])
@require_user
def api_votes_post():
    data = request.get_json(silent=True) or {}
    user = current_phone()
    result_id = data.get("result_id", 0)
    char_pos = data.get("char_pos", -1)
    vote_type = data.get("vote_type", "")
    if vote_type not in ("agree", "dispute"):
        return jsonify({"success": False, "error": "无效投票类型"}), 400
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    if _banned(conn, user):
        conn.close()
        return jsonify({"success": False, "error": "你已被禁言，7 天内不能赞同或质疑"}), 403
    rrow = c.execute("SELECT content, review_status FROM results WHERE id=?", (result_id,)).fetchone()
    if not rrow:
        conn.close()
        return jsonify({"success": False, "error": "成果不存在"}), 404
    if rrow[1] != "已通过":
        conn.close()
        return jsonify({"success": False, "error": "该成果尚未通过审核"}), 400
    content = rrow[0] or ""
    if char_pos < 0 or char_pos >= len(content):
        conn.close()
        return jsonify({"success": False, "error": "字位置无效"}), 400
    today = _today()
    cnt = c.execute(
        "SELECT COUNT(*) FROM votes WHERE user=? AND vote_type=? AND time=?", (user, vote_type, today)
    ).fetchone()[0]
    if cnt >= 20:
        conn.close()
        return jsonify({"success": False, "error": "今日该类型投票已达 20 次上限"}), 429
    existing = c.execute(
        "SELECT id FROM votes WHERE result_id=? AND char_pos=? AND user=?",
        (result_id, char_pos, user),
    ).fetchone()
    if existing:
        c.execute("UPDATE votes SET vote_type=?, time=? WHERE id=?", (vote_type, today, existing[0]))
    else:
        c.execute(
            "INSERT INTO votes (result_id, char_pos, user, vote_type, time) VALUES (?,?,?,?,?)",
            (result_id, char_pos, user, vote_type, today),
        )
    # 触发争议：质疑>赞同 或 质疑>=5
    counts = c.execute(
        "SELECT vote_type, COUNT(*) FROM votes WHERE result_id=? AND char_pos=? GROUP BY vote_type",
        (result_id, char_pos),
    ).fetchall()
    dc = {t: n for t, n in counts}
    dispute_n = dc.get("dispute", 0)
    agree_n = dc.get("agree", 0)
    char = content[char_pos]
    if dispute_n > agree_n or dispute_n >= 5:
        ex = c.execute(
            "SELECT id FROM disputes WHERE result_id=? AND char_pos=? AND status IN ('pending','to_sysadmin')",
            (result_id, char_pos),
        ).fetchone()
        if not ex:
            c.execute(
                "INSERT INTO disputes (result_id, char_pos, char, status, time) VALUES (?,?,?,?,?)",
                (result_id, char_pos, char, "pending", today),
            )
    conn.commit()
    conn.close()
    return jsonify({"success": True, "dispute": dispute_n, "agree": agree_n})


@app.route("/api/votes", methods=["GET"])
def api_votes_get():
    result_id = request.args.get("result_id", 0, type=int)
    user = request.args.get("user", "")
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    per_char = {}
    for char_pos, vote_type, n in c.execute(
        "SELECT char_pos, vote_type, COUNT(*) FROM votes WHERE result_id=? GROUP BY char_pos, vote_type",
        (result_id,),
    ).fetchall():
        d = per_char.setdefault(char_pos, {"agree": 0, "dispute": 0})
        d[vote_type] = n
    my_votes = {}
    if user:
        for char_pos, vote_type in c.execute(
            "SELECT char_pos, vote_type FROM votes WHERE result_id=? AND user=?", (result_id, user)
        ).fetchall():
            my_votes[char_pos] = vote_type
    conn.close()
    return jsonify({"success": True, "votes": per_char, "my_votes": my_votes})


# ---------- 争议裁决 ----------
@app.route("/api/disputes/<int:did>/decide", methods=["POST"])
@require_user
def api_dispute_decide(did):
    data = request.get_json(silent=True) or {}
    decision = data.get("decision", "")
    new_char = data.get("new_char", "")
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    phone = current_phone()
    if not _is_admin(conn, phone):
        conn.close()
        return jsonify({"success": False, "error": "无管理员权限"}), 403
    drow = c.execute("SELECT status FROM disputes WHERE id=?", (did,)).fetchone()
    if not drow:
        conn.close()
        return jsonify({"success": False, "error": "争议不存在"}), 404
    if drow[0] != "pending":
        conn.close()
        return jsonify({"success": False, "error": "该争议已结束"}), 400
    if decision not in ("modify", "keep"):
        conn.close()
        return jsonify({"success": False, "error": "无效决定"}), 400
    if decision == "modify":
        if not (new_char and len(new_char) == 1 and "\u3400" <= new_char <= "\u9fff"):
            conn.close()
            return jsonify({"success": False, "error": "修改决定需提供正确的单个汉字"}), 400
    c.execute(
        "INSERT OR REPLACE INTO admin_decisions (dispute_id, admin_phone, decision, new_char, time) VALUES (?,?,?,?,?)",
        (did, phone, decision, new_char if decision == "modify" else "", _today()),
    )
    if _is_sys_admin(phone):
        # 系统管理员一票裁决，直接执行，无需等其他管理员多数
        _resolve_dispute(conn, did, decision, new_char if decision == "modify" else None)
        conn.commit()
        conn.close()
        return jsonify({"success": True, "resolved": True, "sysadmin": True})
    decided = c.execute(
        "SELECT decision, COUNT(*) FROM admin_decisions WHERE dispute_id=? GROUP BY decision", (did,)
    ).fetchall()
    decided_count = sum(n for _, n in decided)
    total_admins = len(_admin_phones(conn))
    dc = {d: n for d, n in decided}
    top = max(dc.values()) if dc else 0
    resolved = False
    to_sys = False
    if decided_count >= 3:
        if top > 0.5 * decided_count:
            final = max(dc, key=dc.get)
            final_char = None
            if final == "modify":
                mc = c.execute(
                    "SELECT new_char, COUNT(*) FROM admin_decisions WHERE dispute_id=? AND decision='modify' GROUP BY new_char ORDER BY COUNT(*) DESC",
                    (did,),
                ).fetchone()
                final_char = mc[0] if mc else new_char
            _resolve_dispute(conn, did, final, final_char)
            resolved = True
        elif decided_count >= 0.8 * total_admins:
            c.execute("UPDATE disputes SET status='to_sysadmin' WHERE id=?", (did,))
            to_sys = True
    conn.commit()
    conn.close()
    return jsonify({"success": True, "resolved": resolved, "to_sysadmin": to_sys, "decided": decided_count})


@app.route("/api/disputes/<int:did>/sysadmin_decide", methods=["POST"])
@require_user
def api_dispute_sysadmin(did):
    data = request.get_json(silent=True) or {}
    decision = data.get("decision", "")
    new_char = data.get("new_char", "")
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    if not _is_sys_admin(current_phone()):
        conn.close()
        return jsonify({"success": False, "error": "仅系统管理员"}), 403
    if decision not in ("modify", "keep"):
        conn.close()
        return jsonify({"success": False, "error": "无效决定"}), 400
    if decision == "modify":
        if not (new_char and len(new_char) == 1 and "\u3400" <= new_char <= "\u9fff"):
            conn.close()
            return jsonify({"success": False, "error": "修改决定需提供正确的单个汉字"}), 400
    _resolve_dispute(conn, did, decision, new_char if decision == "modify" else None)
    conn.commit()
    conn.close()
    return jsonify({"success": True, "resolved": True})


@app.route("/api/disputes", methods=["GET"])
@require_user
def api_disputes_list():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    if not _is_admin(conn, current_phone()):
        conn.close()
        return jsonify({"success": False, "error": "无管理员权限"}), 403
    rows = c.execute("SELECT * FROM disputes WHERE status IN ('pending','to_sysadmin') ORDER BY id").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        decisions = c.execute(
            "SELECT admin_phone, decision, new_char FROM admin_decisions WHERE dispute_id=? ORDER BY id", (r["id"],)
        ).fetchall()
        d["decisions"] = [dict(x) for x in decisions]
        d["decided_count"] = len(decisions)
        out.append(d)
    conn.close()
    return jsonify({"success": True, "disputes": out})


# ---------- 警告 ----------
@app.route("/api/warnings", methods=["POST"])
@require_user
def api_warnings_post():
    data = request.get_json(silent=True) or {}
    target = data.get("target_phone", "")
    reason = data.get("reason", "")
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    if not _is_admin(conn, current_phone()):
        conn.close()
        return jsonify({"success": False, "error": "无管理员权限"}), 403
    if not re.match(r"^1[3-9]\d{9}$", target or ""):
        conn.close()
        return jsonify({"success": False, "error": "目标手机号无效"}), 400
    c.execute(
        "INSERT INTO warnings (target_phone, admin_phone, reason, status, time) VALUES (?,?,?,?,?)",
        (target, current_phone(), reason or "", "pending", _today()),
    )
    conn.commit()
    conn.close()
    return jsonify({"success": True})


@app.route("/api/warnings/approve", methods=["POST"])
@require_user
def api_warnings_approve():
    data = request.get_json(silent=True) or {}
    target = data.get("target_phone", "")
    decision = data.get("decision", "")  # approve / reject
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    if not _is_sys_admin(current_phone()):
        conn.close()
        return jsonify({"success": False, "error": "仅系统管理员"}), 403
    if decision not in ("approve", "reject"):
        conn.close()
        return jsonify({"success": False, "error": "无效决定"}), 400
    if decision == "approve":
        _add_points(conn, target, -300)
        ban_until = (datetime.date.today() + datetime.timedelta(days=7)).isoformat()
        c.execute("UPDATE accounts SET banned_until=? WHERE phone=?", (ban_until, target))
        c.execute("UPDATE warnings SET status='approved' WHERE target_phone=? AND status='pending'", (target,))
    else:
        c.execute("UPDATE warnings SET status='rejected' WHERE target_phone=? AND status='pending'", (target,))
    conn.commit()
    conn.close()
    return jsonify({"success": True})


# ---------- 管理员面板 / 我的状态 ----------
@app.route("/api/me/status", methods=["GET"])
@require_user
def api_me_status():
    phone = current_phone()
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    row = c.execute("SELECT xp, banned_until FROM accounts WHERE phone=?", (phone,)).fetchone()
    xp = row["xp"] if row else 0
    banned_until = row["banned_until"] if row else ""
    role = "sysadmin" if _is_sys_admin(phone) else ("admin" if _is_admin(conn, phone) else "user")
    # 针对我的劝告/警告（让被劝告者能收到信息）
    warnings = c.execute(
        "SELECT id, reason, status, time, admin_phone FROM warnings WHERE target_phone=? ORDER BY id DESC",
        (phone,),
    ).fetchall()
    conn.close()
    return jsonify({
        "success": True,
        "role": role,
        "points": xp,
        "banned": bool(banned_until and banned_until >= _today()),
        "sys_admin": _is_sys_admin(phone),
        "warnings": [dict(w) for w in warnings],
    })


@app.route("/api/admin/panel", methods=["GET"])
@require_user
def api_admin_panel():
    phone = current_phone()
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    if not _is_admin(conn, phone):
        conn.close()
        return jsonify({"success": False, "error": "无管理员权限"}), 403
    role = "sysadmin" if _is_sys_admin(phone) else "admin"
    pending = c.execute("""
        SELECT r.id, r.name, r.content, r.source, r.time, r.author_name, r.original, r.records, r.image,
            r.user, a.uid AS author_uid
        FROM results r LEFT JOIN accounts a ON a.phone = r.user
        WHERE r.review_status = '待审核' ORDER BY r.id DESC
    """).fetchall()
    disputes = c.execute("""
        SELECT d.*, r.name AS result_name, r.content, r.original, r.source, r.image, r.records
        FROM disputes d LEFT JOIN results r ON r.id = d.result_id
        WHERE d.status='pending' ORDER BY d.id
    """).fetchall()
    to_sys = c.execute("""
        SELECT d.*, r.name AS result_name, r.content, r.original, r.source, r.image, r.records
        FROM disputes d LEFT JOIN results r ON r.id = d.result_id
        WHERE d.status='to_sysadmin' ORDER BY d.id
    """).fetchall()
    warnings = c.execute("SELECT * FROM warnings WHERE status='pending' ORDER BY id").fetchall()
    admins = c.execute("""
        SELECT phone, uid, nickname, xp FROM accounts WHERE phone != ?
        ORDER BY xp DESC LIMIT 6
    """, (_sys_admin_phone(),)).fetchall()
    conn.close()
    return jsonify({
        "success": True,
        "role": role,
        "pending_submissions": [dict(r) for r in pending],
        "disputes": [dict(r) for r in disputes],
        "to_sysadmin_disputes": [dict(r) for r in to_sys],
        "warnings": [dict(r) for r in warnings],
        "admins": [dict(r) for r in admins],
        "sys_admin_phone": _sys_admin_phone(),
    })


# ---------- 点赞 / 评论 ----------
@app.route("/api/likes", methods=["POST"])
@require_user
def api_likes_toggle():
    data = request.get_json(silent=True) or {}
    user = current_phone()  # 强制用登录用户，防止刷他人点赞
    result_id = data.get("result_id", 0)
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    existing = c.execute("SELECT id, count FROM likes WHERE user=? AND result_id=?", (user, result_id)).fetchone()
    if existing:
        c.execute("DELETE FROM likes WHERE user=? AND result_id=?", (user, result_id))
        liked = False
    else:
        c.execute("INSERT INTO likes (user, result_id, time, count) VALUES (?,?,?,1)", (user, result_id, data.get("time", "")))
        liked = True
    conn.commit()
    total = c.execute("SELECT COALESCE(SUM(count),0) FROM likes WHERE result_id=?", (result_id,)).fetchone()[0]
    conn.close()
    return jsonify({"success": True, "liked": liked, "likes": total})


@app.route("/api/comments", methods=["GET"])
def api_comments_list():
    result_id = request.args.get("result_id", 0)
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    rows = c.execute("""
        SELECT cm.id, cm.result_id, cm.content, cm.time, a.uid AS author_uid, a.nickname AS author_name
        FROM comments cm LEFT JOIN accounts a ON a.phone = cm.user
        WHERE cm.result_id = ?
        ORDER BY cm.id ASC
    """, (result_id,)).fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        if not d.get("author_name") and d.get("author_uid") is not None:
            d["author_name"] = "是" + str(d["author_uid"]) + "呀"
        out.append(d)
    return jsonify({"success": True, "comments": out})


@app.route("/api/comments", methods=["POST"])
@require_user
def api_comments_add():
    data = request.get_json(silent=True) or {}
    result_id = data.get("result_id", 0)
    user = current_phone()
    content = (data.get("content", "") or "").strip()
    if not content:
        return jsonify({"success": False, "error": "评论内容为空"}), 400
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("INSERT INTO comments (result_id, user, content, time) VALUES (?,?,?,?)",
              (result_id, user, content, data.get("time", "")))
    conn.commit()
    conn.close()
    return jsonify({"success": True})


# ---------- 公告 ----------
@app.route("/api/announcements", methods=["GET"])
def api_announcements_list():
    """公告列表（公开，按发布时间倒序）。"""
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    rows = c.execute("SELECT id, content, time FROM announcements ORDER BY id DESC").fetchall()
    conn.close()
    return jsonify({"success": True, "announcements": [dict(r) for r in rows]})


@app.route("/api/announcements", methods=["POST"])
@require_user
def api_announcements_add():
    """发布公告（管理员）。发布时间由后端自动生成。"""
    data = request.get_json(silent=True) or {}
    content = (data.get("content") or "").strip()
    if not content:
        return jsonify({"success": False, "error": "公告内容为空"}), 400
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    if not _is_admin(conn, current_phone()):
        conn.close()
        return jsonify({"success": False, "error": "无管理员权限"}), 403
    c.execute("INSERT INTO announcements (content, time) VALUES (?,?)", (content, now))
    row_id = c.lastrowid
    conn.commit()
    conn.close()
    return jsonify({"success": True, "id": row_id, "time": now})


@app.route("/api/announcements/<int:aid>", methods=["POST"])
@require_user
def api_announcements_update(aid):
    """修改公告（管理员）。"""
    data = request.get_json(silent=True) or {}
    content = (data.get("content") or "").strip()
    if not content:
        return jsonify({"success": False, "error": "公告内容为空"}), 400
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    if not _is_admin(conn, current_phone()):
        conn.close()
        return jsonify({"success": False, "error": "无管理员权限"}), 403
    c.execute("UPDATE announcements SET content=? WHERE id=?", (content, aid))
    conn.commit()
    conn.close()
    return jsonify({"success": True})


@app.route("/api/announcements/<int:aid>", methods=["DELETE"])
@require_user
def api_announcements_delete(aid):
    """删除公告（管理员）。"""
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    if not _is_admin(conn, current_phone()):
        conn.close()
        return jsonify({"success": False, "error": "无管理员权限"}), 403
    c.execute("DELETE FROM announcements WHERE id=?", (aid,))
    conn.commit()
    conn.close()
    return jsonify({"success": True})


# ---------- 账号辅助：UID 分配 / 等级 / 经验条 ----------
def _assign_uid(c, phone):
    """分配 UID：已有则保留，没有则按当前最大 UID 顺延（首个 10000）。"""
    row = c.execute("SELECT uid FROM accounts WHERE phone=?", (phone,)).fetchone()
    if row and row[0] is not None:
        return row[0]
    maxuid = c.execute("SELECT MAX(uid) FROM accounts").fetchone()[0]
    return 10000 if maxuid is None else (maxuid + 1)


def level_for_xp(xp):
    """经验值转等级：升到 L+1 级需 L×10 经验（累计到 L 级需 5·L·(L-1) 经验）。"""
    xp = int(xp or 0)
    level = 1
    while 5 * level * (level + 1) <= xp:
        level += 1
    return level


def xp_progress(xp):
    """返回 (level, xp, xp_in_level, xp_to_next)：xp_in_level 是当前等级内进度，xp_to_next 是升到下一级所需经验（经验条最大值）。"""
    xp = int(xp or 0)
    level = level_for_xp(xp)
    xp_start = 5 * (level - 1) * level
    xp_in = xp - xp_start
    xp_next = 10 * level
    return level, xp, xp_in, xp_next


# ---------- 积分 / 管理员 / 系统管理员 ----------
def _sys_admin_phone():
    """唯一的系统管理员（也就是项目负责人本人），高于普通管理员。"""
    return (load_config().get("sys_admin_phone", "") or "").strip()


def _is_sys_admin(phone):
    return bool(phone) and phone == _sys_admin_phone()


def _admin_phones(conn):
    """当前管理员 = 积分排名前 6 的用户（不含系统管理员，需已有积分）。"""
    sa = _sys_admin_phone()
    rows = conn.execute(
        "SELECT phone FROM accounts WHERE phone != ? AND COALESCE(xp,0) > 0 ORDER BY xp DESC LIMIT 6", (sa,)
    ).fetchall()
    return [r[0] for r in rows]


@app.route("/api/leaderboard", methods=["GET"])
@require_user
def api_leaderboard():
    """积分排行榜：公示每个用户的积分、排名、管理员身份（系统管理员不显示）。"""
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    sys_phone = _sys_admin_phone()
    rows = c.execute("SELECT phone, uid, nickname, xp FROM accounts WHERE phone != ? ORDER BY COALESCE(xp,0) DESC, uid ASC", (sys_phone,)).fetchall()
    admin_phones = set(_admin_phones(conn))
    out = []
    rank = 0
    for r in rows:
        rank += 1
        name = (r["nickname"] or "").strip()
        if not name:
            name = "用户" + (str(r["uid"]) if r["uid"] is not None else "")
        out.append({
            "rank": rank,
            "name": name,
            "uid": r["uid"],
            "points": r["xp"] or 0,
            "is_admin": r["phone"] in admin_phones,
        })
    conn.close()
    return jsonify({"success": True, "leaderboard": out})


@app.route("/api/admin/users", methods=["GET"])
@require_user
def api_admin_users():
    """系统管理员查看所有用户的个人信息（不含个人成果库）。"""
    phone = current_phone()
    if not _is_sys_admin(phone):
        return jsonify({"success": False, "error": "仅系统管理员可查看"}), 403
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    rows = c.execute("SELECT phone, uid, nickname, signature, xp, last_login, banned_until FROM accounts ORDER BY COALESCE(xp,0) DESC").fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["xp"] = d.get("xp") or 0
        out.append(d)
    return jsonify({"success": True, "users": out})


def _is_admin(conn, phone):
    if _is_sys_admin(phone):
        return True
    return phone in _admin_phones(conn)


def _today():
    return datetime.date.today().isoformat()


def _add_points(conn, phone, delta):
    if phone and delta:
        conn.execute("UPDATE accounts SET xp = xp + ? WHERE phone = ?", (delta, phone))


def _daily_workbench_bonus(conn, phone):
    """每天登录并使用工作台 +20 积分（每天一次），返回本次是否发放。"""
    today = _today()
    row = conn.execute("SELECT last_checkin FROM accounts WHERE phone=?", (phone,)).fetchone()
    if row and row[0] != today:
        conn.execute("UPDATE accounts SET xp = COALESCE(xp,0) + 20, last_checkin=? WHERE phone=?", (today, phone))
        return True
    return False


def _daily_batch():
    """每天 0 点统计前一天登录/审核情况，给管理员扣分（幂等，同一天只跑一次）。"""
    today = _today()
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    last = c.execute("SELECT value FROM meta WHERE key='last_daily_batch'").fetchone()
    if last and last[0] == today:
        conn.close()
        return
    c.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('last_daily_batch', ?)", (today,))
    now = datetime.date.today()
    for phone in _admin_phones(conn):
        # 1) 管理员连续不登录：>=3 天每天扣 100
        row = c.execute("SELECT last_login FROM accounts WHERE phone=?", (phone,)).fetchone()
        if row and row[0]:
            try:
                days = (now - datetime.date.fromisoformat(row[0])).days
            except Exception:
                days = 0
            if days >= 3:
                _add_points(conn, phone, -100)
        # 2) 管理员有争议不处理：pending 争议超 7 天未表态，第 7 天扣 60，之后每天扣 30
        for did, dtime in c.execute("SELECT id, time FROM disputes WHERE status='pending'").fetchall():
            try:
                dp = (now - datetime.date.fromisoformat(dtime)).days
            except Exception:
                continue
            if dp >= 7 and not c.execute(
                "SELECT 1 FROM admin_decisions WHERE dispute_id=? AND admin_phone=?", (did, phone)
            ).fetchone():
                _add_points(conn, phone, -(60 if dp == 7 else 30))
    conn.commit()
    conn.close()


def _daily_batch_loop():
    """后台线程：每天 0 点（00:00:05）跑一次扣分统计。"""
    while True:
        now = datetime.datetime.now()
        nxt = (now + datetime.timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)
        time.sleep(max(1.0, (nxt - now).total_seconds()))
        try:
            _daily_batch()
        except Exception:
            pass


def _banned(conn, phone):
    """是否处于禁言期（禁止赞同/质疑）。"""
    row = conn.execute("SELECT banned_until FROM accounts WHERE phone=?", (phone,)).fetchone()
    if not row or not row[0]:
        return False
    return row[0] >= _today()


def _apply_login_penalty(conn, phone):
    """管理员连续不登录扣分（懒计算）：>=3 天扣 100，往后每多一天再扣 100。"""
    if not _is_admin(conn, phone):
        return
    row = conn.execute("SELECT last_login FROM accounts WHERE phone=?", (phone,)).fetchone()
    if not row or not row[0]:
        return
    try:
        days = (datetime.date.today() - datetime.date.fromisoformat(row[0])).days
    except Exception:
        return
    if days >= 3:
        _add_points(conn, phone, -(100 + (days - 3) * 100))


def _extract_learned_errors(conn, result_id, records):
    """把已通过成果的纠错记录（错字→正字）写入 learned_errors，动态丰富易错字库。"""
    if not records:
        return
    try:
        arr = json.loads(records) if isinstance(records, str) else records
    except Exception:
        return
    today = _today()
    for r in arr:
        if not isinstance(r, dict):
            continue
        wrong = str(r.get("wrong", "")).strip()
        correct = str(r.get("correct", "")).strip()
        if len(wrong) != 1 or len(correct) != 1:
            continue
        if not ("\u3400" <= wrong <= "\u9fff") or not ("\u3400" <= correct <= "\u9fff"):
            continue
        if wrong == correct:
            continue
        conn.execute(
            "INSERT INTO learned_errors (correct, wrong, alt, result_id, time) VALUES (?,?,?,?,?)",
            (correct, wrong, "", result_id, today),
        )


def _snapshot_result(conn, result_id, action):
    """快照成果当前内容到 results_history，用于追踪数据历史版本。"""
    row = conn.execute("SELECT content, records FROM results WHERE id=?", (result_id,)).fetchone()
    if row:
        conn.execute(
            "INSERT INTO results_history (result_id, content, records, action, time) VALUES (?,?,?,?,?)",
            (result_id, row[0], row[1] or "", action, _today()),
        )


@app.route("/api/results/<int:rid>/history", methods=["GET"])
@require_user
def api_results_history(rid):
    """返回某成果的历史版本快照（含当前版本），用于追踪数据历史。"""
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    row = c.execute("SELECT user FROM results WHERE id=?", (rid,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"success": False, "error": "成果不存在"}), 404
    phone = current_phone()
    if row["user"] != phone and not _is_admin(conn, phone):
        conn.close()
        return jsonify({"success": False, "error": "无权限查看"}), 403
    current = c.execute("SELECT content, records, time FROM results WHERE id=?", (rid,)).fetchone()
    hist = c.execute(
        "SELECT content, records, action, time FROM results_history WHERE result_id=? ORDER BY id DESC",
        (rid,),
    ).fetchall()
    conn.close()
    return jsonify({
        "success": True,
        "current": dict(current) if current else None,
        "history": [dict(h) for h in hist],
    })


def _resolve_dispute(conn, dispute_id, decision, new_char=None):
    """按裁决执行：修改该字或保持不变，清空该字投票，给猜中用户 +50 积分。"""
    row = conn.execute(
        "SELECT result_id, char_pos, char FROM disputes WHERE id=?", (dispute_id,)
    ).fetchone()
    if not row:
        return
    result_id, char_pos, old_char = row[0], row[1], row[2]
    voted = conn.execute(
        "SELECT user, vote_type FROM votes WHERE result_id=? AND char_pos=?", (result_id, char_pos)
    ).fetchall()
    match_type = "dispute" if decision == "modify" else "agree"
    for vuser, vtype in voted:
        if vtype == match_type:
            _add_points(conn, vuser, 50)
    # 修改该字（改前先快照旧版本，便于追踪历史）
    if decision == "modify" and new_char:
        rrow = conn.execute("SELECT content FROM results WHERE id=?", (result_id,)).fetchone()
        if rrow and rrow[0]:
            content = rrow[0]
            if 0 <= char_pos < len(content):
                _snapshot_result(conn, result_id, "dispute_modify")
                conn.execute(
                    "UPDATE results SET content=? WHERE id=?",
                    (content[:char_pos] + new_char + content[char_pos + 1:], result_id),
                )
    conn.execute("DELETE FROM votes WHERE result_id=? AND char_pos=?", (result_id, char_pos))
    conn.execute("UPDATE disputes SET status='resolved' WHERE id=?", (dispute_id,))


# ---------- 账号资料（个人主页 / 按 UID 查询） ----------
@app.route("/api/accounts", methods=["POST"])
@require_user
def api_accounts_upsert():
    """更新本人资料（昵称/签名/头像/隐私），可选改密码。手机号强制用登录用户，无法改他人。"""
    data = request.get_json(silent=True) or {}
    phone = current_phone()
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    row = c.execute("SELECT * FROM accounts WHERE phone=?", (phone,)).fetchone()
    existing = dict(row) if row else None
    def pick(key, default):
        if key in data and data[key] is not None:
            return data[key]
        return existing.get(key, default) if existing else default
    nickname = pick("nickname", "")
    signature = pick("signature", "")
    avatar = pick("avatar", "")
    hide_signature = int(pick("hide_signature", 0) or 0)
    hide_phone = int(pick("hide_phone", 1) or 1)
    pass_val = existing.get("pass", "") if existing else ""
    xp = existing.get("xp", 0) if existing else 0
    last_checkin = existing.get("last_checkin", "") if existing else ""
    # 可选改密码
    if data.get("password"):
        pw = data["password"]
        if len(pw) < 6 or not re.search(r"[A-Za-z]", pw) or not re.search(r"\d", pw):
            return jsonify({"success": False, "error": "密码至少 6 位且需同时含字母和数字"}), 400
        pass_val = generate_password_hash(pw)
    uid = _assign_uid(c, phone)
    c.execute("""INSERT OR REPLACE INTO accounts (phone, uid, pass, nickname, signature, avatar, hide_signature, hide_phone, xp, last_checkin)
                 VALUES (?,?,?,?,?,?,?,?,?,?)""",
              (phone, uid, pass_val, nickname, signature, avatar, hide_signature, hide_phone, xp, last_checkin))
    conn.commit()
    conn.close()
    return jsonify({"success": True, "uid": uid})


@app.route("/api/accounts/<phone>", methods=["GET"])
@require_user
def api_accounts_get(phone):
    # 只能查自己的账号（管理员可查任意）
    if phone != current_phone() and not _is_sys_admin(current_phone()):
        return jsonify({"success": False, "error": "无权限"}), 403
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    row = c.execute("SELECT phone, uid, nickname, signature, avatar, hide_signature, hide_phone, xp, last_checkin FROM accounts WHERE phone=?", (phone,)).fetchone()
    conn.close()
    if not row:
        return jsonify({"success": True, "account": {"phone": phone, "uid": None, "nickname": "", "signature": "", "avatar": "", "xp": 0, "level": 1, "xp_in_level": 0, "xp_to_next": 10, "checked_today": False}})
    d = dict(row)
    lv, x, xi, xn = xp_progress(d.get("xp"))
    d["level"] = lv
    d["xp_in_level"] = xi
    d["xp_to_next"] = xn
    d["checked_today"] = (d.get("last_checkin") == datetime.date.today().isoformat())
    return jsonify({"success": True, "account": d})


@app.route("/api/accounts/uid/<int:uid>", methods=["GET"])
def api_accounts_by_uid(uid):
    """查看指定 UID 用户的公开个人中心（只读，尊重隐私设置，不返回手机号）。"""
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    row = c.execute("SELECT uid, nickname, signature, avatar, phone, hide_signature, hide_phone, xp FROM accounts WHERE uid=?", (uid,)).fetchone()
    conn.close()
    if not row:
        return jsonify({"success": True, "account": {"uid": uid, "nickname": "", "signature": "", "avatar": "", "xp": 0, "level": 1, "xp_in_level": 0, "xp_to_next": 10}})
    d = dict(row)
    if d.get("hide_signature"):
        d["signature"] = ""
    d.pop("phone", None)  # 公开个人中心永不返回手机号
    d.pop("hide_signature", None)
    d.pop("hide_phone", None)
    lv, x, xi, xn = xp_progress(d.get("xp"))
    d["level"] = lv
    d["xp_in_level"] = xi
    d["xp_to_next"] = xn
    return jsonify({"success": True, "account": d})




@app.route("/api/results/<int:rid>", methods=["DELETE"])
@require_user
def api_results_delete(rid):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    # 系统管理员可删除任意成果；普通用户/管理员仅能删除本人成果
    if _is_sys_admin(current_phone()):
        c.execute("DELETE FROM results WHERE id=?", (rid,))
    else:
        c.execute("DELETE FROM results WHERE id=? AND user=?", (rid, current_phone()))
    conn.commit()
    conn.close()
    return jsonify({"success": True})


# ---------- 静态页面托管 ----------
@app.route("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


_ALLOWED_STATIC = {
    "index.html", "login.html", "app.html", "profile.html",
    "result.html", "settings.html", "announcements.html",
    "ui.js", "config.js", "yicuoziku.json",
}


@app.route("/<path:filename>")
def static_files(filename):
    # 白名单：仅放行前端页面与公共脚本，其余（含配置/数据库/备份文件）一律拒绝
    if filename not in _ALLOWED_STATIC:
        return jsonify({"error": "forbidden"}), 403
    return send_from_directory(STATIC_DIR, filename)


# ---------- 安全响应头（防点击劫持 / XSS） ----------
@app.after_request
def add_security_headers(resp):
    """安全响应头：防点击劫持、MIME 嗅探、XSS 等。"""
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-XSS-Protection"] = "1; mode=block"
    # CSP：本项目大量使用内联脚本/样式，故允许 unsafe-inline；主要阻断外部资源加载
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self' 'unsafe-inline' 'unsafe-eval' data: blob:; "
        "img-src 'self' data: blob:; connect-src 'self';"
    )
    return resp


if __name__ == "__main__":
    init_db()
    threading.Thread(target=_daily_batch_loop, daemon=True).start()
    host = os.environ.get("HOST", "127.0.0.1")   # 设 HOST=0.0.0.0 可让局域网内其他人访问
    print("=" * 52)
    print(" 古籍文本智能纠错审核系统 —— 后端已启动")
    print(" 本机访问： http://127.0.0.1:5000/")
    if host != "127.0.0.1":
        print(" 局域网访问： http://<本机IP>:5000/")
    print(" 停止服务：按 Ctrl + C")
    print("=" * 52)
    app.run(host=host, port=5000, debug=False)
