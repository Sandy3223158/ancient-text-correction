# 古籍文本智能纠错审核系统

> 我们是来自 SCUT 百步梯创新学院的大一新生 Saanndyceng、Happyzz、lllkr、ZZjason、良辰、二水马，这是我们课题设计的成品。

面向古籍文本的智能纠错与审核平台。上传古籍图片，系统通过双 OCR 引擎与大语言模型语义分析自动标出可疑字，用户逐条确认修正，全程留痕、可追溯，并引入众包治理机制与易错字库动态反哺，实现「越用越准」的自我增强。

## 功能特性

- 双 OCR 交叉识别：百度 OCR（accurate）+ 千问 qwen-vl-ocr 双引擎并行比对
- 三路标可疑字：文本差异 + 双 OCR 差异 + 大模型语义，三路取并集
- 智能纠错：候选修正、手动改字、删除、加字、AI 断句、原文只读比对
- 众包治理：积分前 6 名自动当管理员、争议多票裁决、系统管理员一票裁决、提醒劝告
- 数据闭环：审核通过的纠错自动反哺易错字库，越用越准

## 技术栈

- 后端：Python Flask + SQLite
- 前端：原生 HTML / CSS / JavaScript（多页面，移动端适配）
- AI：百度 OCR + 千问 qwen-vl-ocr + DeepSeek

## 快速开始

1. 安装依赖：
   ```bash
   pip install -r requirements.txt
   ```
2. 配置密钥：复制 `config.example.json` 为 `config.json`，填入你的 API 密钥（见下方配置说明）
3. 启动：
   ```bash
   python server.py
   ```
   浏览器打开 http://127.0.0.1:5000/

   Windows 用户可直接双击「一键启动.bat」。

## 配置说明

在 `config.json` 中填写以下密钥（均需自行申请）：

| 字段 | 说明 |
| --- | --- |
| api_key / secret_key | 百度 OCR（文字识别）密钥 |
| qwen_api_key | 阿里云百炼（DashScope）千问 API Key |
| deepseek_api_key | DeepSeek API Key |
| sys_admin_phone | 系统管理员手机号（必填，否则系统无系统管理员） |

> 环境变量（优先于 config.json）：`BAIDU_API_KEY`、`BAIDU_SECRET_KEY`、`DASHSCOPE_API_KEY`（千问）、`DEEPSEEK_API_KEY`、`SYS_ADMIN_PHONE`、`TOKEN_SECRET`（签名密钥，强烈建议设置强随机值）。
>
> 若未设置 `TOKEN_SECRET`，程序会临时生成随机密钥并在控制台警告——此时重启后所有用户需重新登录。生产部署请务必显式设置。

## 目录结构

```
├── server.py            后端主程序（Flask）
├── requirements.txt     依赖清单
├── config.example.json  配置模板（复制为 config.json 后填密钥）
├── yicuoziku.json       古籍 OCR 易错字库（158 组）
├── index.html           欢迎页
├── login.html           登录/注册
├── app.html             工作台（识别、纠错、审核中心、排行榜）
├── profile.html         个人中心
├── result.html          成果详情
├── settings.html        设置
├── announcements.html   公告
├── ui.js / config.js    前端公共脚本
└── 一键启动.bat          Windows 一键启动
```

## 说明

本仓库不含任何 API 密钥和用户数据。请勿将你的 `config.json`、`records.db` 提交到 Git；它们已在 `.gitignore` 中忽略。

## 免责声明

本系统为课程课题作品，仅用于学习交流。
