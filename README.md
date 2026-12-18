# AI 技术日报 · GitHub Actions + 飞书

每天北京时间 **09:00**，由 GitHub 的云端服务器自动搜集最新 AI 技术动态，筛选、去重、翻译成中文，并以飞书卡片推送到指定群聊。电脑关机、休眠或断网都不影响运行。

## 它会做什么

1. 并行抓取 18 个信息源：AI 实验室官方博客、arXiv、GitHub 新项目、Hacker News，以及中英文科技媒体。
2. 只保留回看窗口内的新内容，按来源权重、时效性、事件信号和社区热度排序并去重。
3. 尽量覆盖所有关注方向：
   - 大模型与前沿动态
   - AI 编程与开发工具
   - 开源模型与工具
   - 论文研究
   - AI 产品与应用
   - 行业动态与融资
4. 用模型从候选里选出约 10-12 条重要动态，把英文标题和摘要翻译成中文，并解释“是什么 + 为什么值得关注”。
5. 推送一张飞书互动卡片，同时把完整 Markdown 归档到本次 GitHub Actions 运行的 Artifacts 中（保留 30 天）。

如果当天没有足够重要的新内容，它会在卡片里如实说明，不会拿旧闻凑数。工作日先看过去约 30 小时；若候选少于 8 条，会自动回看到最多 72 小时，并在卡片里标明窗口。

## 信息源

- **官方 / 实验室**：OpenAI News、Google AI Blog、Google DeepMind、Anthropic（官网 Sitemap）、GitHub Blog · AI & ML
- **开源 / 社区**：Hugging Face Blog、GitHub 新建 AI 项目、Hacker News
- **论文**：arXiv cs.AI
- **英文媒体**：The Verge、TechCrunch、Ars Technica、VentureBeat、MIT Technology Review、Wired、ZDNET
- **中文媒体**：量子位、InfoQ AI

信息源配置在 [`sources.json`](sources.json)，可以自行增删。单个源临时超时或限流不会拖垮整次运行；如果所有源都失败，工作流会报错，而不会发送一条误导性的“今天没有新闻”。

## 一次性配置

### 1. 准备 GitHub 私有仓库

在 GitHub 新建一个私有仓库，例如 `ai-daily-radar`，把本项目全部文件上传到默认分支（`main`）。

### 2. 创建飞书群自定义机器人

1. 打开接收日报的飞书群，进入 **设置 → 群机器人 → 添加机器人 → 自定义机器人**。
2. 机器人名字可以填「AI 技术日报」。
3. 复制生成的 **Webhook 地址**，格式类似 `https://open.feishu.cn/open-apis/bot/v2/hook/...`。
4. 安全设置建议勾选 **签名校验**，并保存生成的密钥。
   - 如果改用「自定义关键词」，关键词填 `AI 技术日报` 即可，因为每张卡片的标题都包含这六个字。

> Webhook 地址相当于向群里发消息的凭证，不要提交到代码、Issue 或公开聊天中。

### 3. 配置 GitHub Actions Secrets

进入仓库 **Settings → Secrets and variables → Actions → New repository secret**。

必填：

| Secret | 说明 |
| --- | --- |
| `FEISHU_WEBHOOK` | 飞书自定义机器人的完整 Webhook 地址 |

按飞书机器人设置二选一：

| Secret | 说明 |
| --- | --- |
| `FEISHU_WEBHOOK_SECRET` | 开启「签名校验」时填写；脚本会按飞书规则生成 `timestamp` 和 `sign` |
| 自定义关键词 `AI 技术日报` | 不开启签名校验时的替代方案，无需额外 Secret |

### 4. 配置模型（强烈推荐）

有模型密钥时，日报会经过一次完整的中文编辑：选稿、去重、归纳重点和翻译质量都明显更好。

**方案 A：Google Gemini（配置最简单）**

| Secret | 说明 |
| --- | --- |
| `GEMINI_API_KEY` | 在 Google AI Studio 创建的 API Key |
| `GEMINI_MODEL` | 可选；不填时脚本会自动列出可用模型并优先选稳定的 Flash / Flash-Lite 型号 |

**方案 B：任意 OpenAI 兼容接口（DeepSeek、OpenAI、通义千问、OpenRouter 等）**

| Secret | 示例 |
| --- | --- |
| `LLM_API_KEY` | 服务商 API Key |
| `LLM_BASE_URL` | `https://api.deepseek.com/v1` 或 `https://api.openai.com/v1` |
| `LLM_MODEL` | `deepseek-chat`、`gpt-4o-mini` 等 |
| `LLM_MAX_TOKENS` | 可选；单次最大输出 token，默认 `8192`。若模型输出被截断，脚本会自动尝试提升到 `16384` |

三种 Secret 要同时填写；脚本会请求 `{LLM_BASE_URL}/chat/completions`。如果同时配置了方案 A 和 B，优先使用方案 B。

**不配置模型也能跑**：会自动降级为「基础翻译模式」，用公开翻译接口翻译英文标题和摘要，并按固定规则选稿。该模式不保证翻译质量，公共翻译接口也可能限流，因此只建议作为兜底。

### 5. 手动试跑

进入仓库 **Actions → AI Daily Radar → Run workflow**。

- 直接运行：生成日报并推送到飞书。
- 勾选 **Only build the report artifact; do not send a Feishu message**：只生成报告，不推送，用来先检查内容。

运行结束后，在本次运行的 **Artifacts → ai-daily-radar-<run_id>** 里可以看到归档的 Markdown 和 JSON。

## 定时规则

[`.github/workflows/daily.yml`](.github/workflows/daily.yml) 中的计划任务：

```yaml
on:
  schedule:
    - cron: "0 1 * * *"
```

GitHub Actions 的 Cron 使用 UTC，`01:00 UTC` 等于北京时间 `09:00`（中国不实行夏令时）。

GitHub 的免费/共享 runner 可能晚几分钟到几十分钟启动，这是平台调度延迟，不是脚本问题。若需要严格 09:00:00 触发，需要改用 Cloudflare Workers Cron 或自己的常在线服务器。

## 本地运行

只需要 Python 3.11+，没有第三方 Python 依赖。

```powershell
# 只生成报告，不发送飞书（推荐先跑这个）
python scripts/radar.py --dry-run --output-dir reports

# 跳过模型，测试基础翻译模式
python scripts/radar.py --dry-run --no-llm --output-dir reports

# 设置环境变量后真实推送
$env:FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/..."
$env:FEISHU_WEBHOOK_SECRET = "签名校验密钥（如已开启）"
$env:GEMINI_API_KEY = "..."
python scripts/radar.py --output-dir reports
```

运行单元测试：

```powershell
python -m unittest discover -s tests -v
```

## 常用改动

- **改推送时间**：修改 `.github/workflows/daily.yml` 的 Cron；记住 `北京时间 = UTC + 8 小时`。
- **改关注方向或信息源**：编辑 `sources.json`。`weight` 越高，该来源在选稿时越靠前；`ai_filter: true` 表示对综合类 Feed 只保留命中 AI 关键词的文章。
- **改条数 / 回看窗口**：工作流里增加环境变量 `MAX_ITEMS`、`PRIMARY_LOOKBACK_HOURS`、`MAX_LOOKBACK_HOURS`。默认分别是 `12`、`30`、`72`。
- **改卡片样式**：修改 `scripts/radar.py` 中的 `render_feishu_markdown()`；卡片标题由 `main()` 里的 `title` 生成。
- **停用电脑上的本机定时任务**：云端工作流成功运行后，把 Codex 里每天 09:00 的本机任务暂停或删除，避免电脑开机时收到重复日报。

## 排错

- **飞书返回 `sign match fail` / `19021`**：`FEISHU_WEBHOOK_SECRET` 填错，或飞书没有开启签名校验却填了旧密钥；两边保持一致。
- **飞书提示关键词不匹配**：检查是否选用了「自定义关键词」且填写了 `AI 技术日报`，或者改用签名校验。
- **日志里个别 Source failed 或 HTTP 429**：某个网站临时超时或限流，其他来源会继续运行；连续多天失败再到 `sources.json` 里替换链接。
- **`all sources failed`**：通常是 GitHub 外网或配置错误；打开本次 Actions 日志查看各 Source 的错误。
- **模型调用失败自动降级**：看日志中的 `LLM brief failed`；确认 Secret 名称、Key 余额/配额和 `LLM_BASE_URL` 是否包含正确的版本路径（如 `/v1`）。

## 隐私说明

采集的都是公开发布的资讯。启用模型时，候选标题和摘要会发送给你选择的模型服务商用于筛选和翻译；未启用模型时，仅会调用公共翻译接口翻译入选的英文标题和摘要。飞书 Webhook 与所有 API Key 只应放在 GitHub Secrets 中。
