# WeCom Autopilot（企业微信无人值守售后自动处理）

基于 Windows 桌面自动化（`visual_roi` + `PrintWindow`）+ 通用多 API / 本地视觉大模型路由（LM Studio `qwen/qwen2.5-vl-7b`）+ Playwright 银杏售后插件 Web 执行器 + FastAPI 可视化控制台的无人值守工作流框架。

> **重要安全说明**：仓库内 `config/` 包含真实门店清单与售后群白名单规则，请务必托管在 **GitHub 私有仓库（Private）**，且切勿提交 `.env`、`data/*.db`、`browser_profile/` 或 `logs/`。

## 核心特性

1. **多大模型 API + 本地多模态视觉模型一键启停**：
   - 支持 Gemini、DeepSeek、通义千问、智谱 GLM、Kimi、豆包、硅基流动、腾讯混元、百度千帆、MiniMax、OpenAI 兼容接口与 Anthropic，支持按序自动降级与 PII 本地脱敏。
   - 控制台内置 **LM Studio 本地模型开关**（推荐 `qwen/qwen2.5-vl-7b`，支持图片读会员 ID），随时一键加载/卸载释放显存。
2. **外部群免 `@我` 智能识别 + 4 秒发送人分桶防抖**：
   - 自动识别消息载体（文本/图片/语音/文件/卡片/系统通知/撤回），过滤同事、群机器人及寒暄词。
   - `DebounceBuffer` 按发送人隔离分桶（防止同事秒回覆盖客户请求）并自动折叠 OCR 抖动重复行。
3. **连锁级门店清单模糊匹配（57 连锁 / 691 门店）**：
   - 按 `精确别名 > 人工记忆 > 连锁清单（正文 > 昵称 > 群标题）` 优先级匹配，支持字面/拼音/错字容错、跨服务器迁移活跃主服消歧、单店子群直命，严禁多门店大群误选连锁总店空壳，且严格坚守连锁边界禁止跨连锁跳店。
4. **银杏售后 Web 端综合工作流 & 4 条智能选券规则**：
   - 支持单步与 2~3 步复合工作流（先核销/扣积分、后补网费/发券/改等级），涵盖：补扣网费、发券、核销/作废券、换券、补扣/清零积分、修改等级、查询会员信息、**网费清空（自动查本金+赠送 → 清除本金 + 扣除全部赠送）**。
   - 取消券子门店优先并回退主连锁；发券严格仅子门店、排除限领/过期、优先全区域并支持小时/通宵/夜机/早包/早鸟同义词。
5. **多层安全风控**：
   - 默认 `shadow_mode: true`、`shadow_skip_web_browser: true`、`dry_run_writes: true`（仅推演记录拟回复，绝不发企微消息、绝不写银杏后台）。
   - 自动拦截 `(不补网费)` 群、退款请求、跨店/跨号转移、抵扣券改通用、核销所有券、大额粘连异常与金额核对不一致，并支持人工纠偏自动沉淀长期记忆。

---

## 协作者快速上手（支持 Antigravity 多人协作）

仓库根目录已内置两份协作核心文档：
- **[`AGENTS.md`](./AGENTS.md)**：协作者克隆后直接用 **Antigravity** 打开本项目作为工作区，Agent 会自动加载完整架构说明、安全红线、Windows/LM Studio 注意事项与协作规范。
- **[`DEV_NOTES.md`](./DEV_NOTES.md)**：**项目开发注意事项与共同开发变更记录（必读 & 必写）**——沉淀了全部企微抓取、银杏选券/积分/门店风控坑点；后续所有共同开发者每次改动、修 Bug 或新增规则后，都必须把新的注意事项追加记录到 `DEV_NOTES.md` 中随代码一起提交。

### 1. 克隆并初始化本地环境（Windows / PowerShell）

```powershell
git clone https://github.com/tiaotiaohuang0815-ctrl/tiaotiaohuang.git
Set-Location tiaotiaohuang

python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\playwright.exe install chromium
Copy-Item .env.example .env
```

### 2. 运行全量回归测试（确认环境正常）

```powershell
.\.venv\Scripts\pytest.exe -q
```

### 3. 启动可视化控制台

```powershell
.\.venv\Scripts\python.exe -m src.main --mode ui --host 127.0.0.1 --port 8765
```

浏览器访问 `http://127.0.0.1:8765` 即可：
- 在右上角一键启停本地 **LM Studio (`qwen/qwen2.5-vl-7b`)** 或在「大模型 API 通道」配置云端 API Key；
- 在「总览与模拟沙盒」一键启停**影子试跑监听**或离线沙盒模拟测试；
- 在「回复逻辑编排」「Web 操作流编排」「门店识别与别名」「人工处理与自动记忆」页面可视化调优。

### 4. 校准本机企微窗口 ROI（如需在本机跑实时监听）

```powershell
.\.venv\Scripts\python.exe tools\calibrate_roi.py
```

检查 `logs/calibration/roi_preview_*.png`；如需暂停自动处理，可在根目录创建空文件 `PAUSE` 或在控制台点击紧急暂停。
