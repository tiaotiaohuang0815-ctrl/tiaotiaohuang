---
description: WeCom Autopilot project architecture, safety guardrails, local LM Studio workflow, and 2-person Antigravity collaboration rules.
---

# WeCom Autopilot — Antigravity Workspace Rules (`AGENTS.md`)

> 本文件供团队所有使用 **Antigravity** 的开发者自动加载。拉取仓库并打开本目录作为工作区后，请严格遵守以下架构约定与安全红线。
>
> **必读与必写文档**：完整的实战注意事项、业务坑点与团队持续记录沉淀在根目录 **[`DEV_NOTES.md`](./DEV_NOTES.md)**。开工前必须先读 `DEV_NOTES.md`；每次新增功能、修复 Bug、调整规则或踩到新坑，**提交代码前必须将新的注意事项与记录追加填入 `DEV_NOTES.md` 第 6 节《共同开发变更与踩坑日志》**。

## 1. 项目概览与核心目录

Windows 企业微信（`5.0.16.6016` / `WeWorkWindow`）无人值守自动处理 + 通用多 API / 本地视觉大模型路由 + 银杏售后插件 Web 端（Playwright）自动化执行 + FastAPI 可视化控制台。

- `src/listener/`
  - `wecom_uia.py`：`visual_roi` + `PrintWindow` 被动影子扫屏、RapidOCR 横向行聚类、OCR 群名/昵称修复、`DebounceBuffer`（**按发送人隔离分桶**，防止同事秒回覆盖客户消息，同时折叠同发件人 OCR 抖动重复行）。
  - `message_types.py`：消息载体识别（文本/图片/语音/文件/卡片/表情/系统通知/撤回）。
  - `ocr.py`：OpenCV 未读红点检测 + RapidOCR 封装。
- `src/brain/`
  - `classifier.py`：两段式预筛（同事/机器人/系统通知/退款敏感词 0ms 拦截）+ 外部群免 `@我` 语义分类。
  - `composite.py`：1~N 步复合动作规划器（先扣/核销、后补/发券/改等级）、中阿数字与多 UID 展开、动作去重、多行分 UID 隔离解析、跨店/跨号/大额/OCR 漏字风控拦截。
  - `coupon_matcher.py`：4 条智能选券业务规则（取消券子门店优先并自动回退主连锁；发券严格仅子门店；全区域优先、排除限领/过期；支持小时/通宵/夜机/早包/早鸟同义词）。
  - `store_catalog.py` & `store_resolver.py`：连锁级门店清单模糊匹配（字面 + 拼音 + 别名 + 活跃主服在线数消歧），当前覆盖 71 个连锁 / 776 家实景门店。
  - `router.py`：业务编排、PII 脱敏/还原、人工记忆召回、大模型封闭式门店兜底（严格剔除停用店与连锁总店空壳）、意图误触发守卫。
  - `providers.py` & `local_llm.py`：统一多 API 通道（Gemini / DeepSeek / 通义 / 智谱 / Kimi / 豆包 / 硅基流动 / 混元 / 千帆 / MiniMax / OpenAI / Anthropic）+ 本地 LM Studio（`qwen/qwen2.5-vl-7b`）一键启停与显存释放。
- `src/web_actions/`
  - `flow_runner.py` & `browser.py`：Playwright 持久化登录态执行器，支持 `yinxing_netfee_adjust`、`yinxing_issue_coupon`、`yinxing_cancel_coupon`、`yinxing_update_level`、`yinxing_points_adjust`、`yinxing_member_info`、`yinxing_clear_netfee`（查余额 → 清除本金 + 扣除全部赠送）。
- `src/web_ui/`：`server.py` + `static/` FastAPI 可视化控制台（`http://127.0.0.1:8765`）。
- `src/storage/db.py`：SQLite 状态库（消息去重、审计日志、待人工队列、人工纠偏记忆）。
- `config/`：`settings.yaml`、`action_flows.yaml`、`replies.yaml`、`store_catalog.yaml`、`store_aliases.yaml`、`uia_selectors.yaml`。
- `tests/`：全量自动化回归测试（当前 74 项）。

## 2. 不可违背的安全红线

1. **默认影子安全态**：切勿在未经用户明确确认的情况下关闭 `shadow_mode: true`、`shadow_skip_web_browser: true` 或 `dry_run_writes: true`；测试或开发阶段严禁向真实企微群发消息或对银杏后台做真实写入。
2. **业务硬拦截不可削弱**：
   - 群标题含 `不补网费` 时必须硬拦截所有 `yinxing_netfee_adjust` 转人工；
   - 退款类请求（`退...款`、`还能退吗`、`这个退一下`、`退一下...充值/台球费/押金`）、跨店/跨号转移、`抵扣券改通用`、`核销所有券`、「补 N 停车费 M 次」多次总额歧义、单笔 `abs(money) > 2000` 必须拦截转人工；
   - 多门店大群缺少分店线索时，严禁默认选中连锁总店/主连锁空壳记录（`is_chain_hq_store`）；
   - **严格连锁边界隔离**：严禁自动跨连锁跳店匹配（例如备注沿用旧名「绿道电竞虎猫店」实际是酷玩下「云小样电竞（东湖店）73703/74519」），凡在当前群绑定连锁内无明确匹配一律转人工，由人工在队列核实后决定是否写入记忆；
   - **退回/返还积分增量铁律**：遇到「扣掉券退回 N 积分」一律走增量 `points_delta="+N"`（后台先查原积分再叠加），严禁误当成 `target_points="N"` 覆盖清空老会员总积分；
   - **裸 ID 与按小时补网费守卫**：无截图纯数字裸 8 位 ID（含 `17号ID28755304`）一律转人工；「加/补 N 小时网费」缺具体元数时清空猜测金额并主动追问网费金额（元），若已给出具体元数（如 `补两个小时网费59.6`）则直接按补网费处理、严禁误发时长券；
   - **修改正则 / Prompt 前必查反例**：严禁破坏 [`DEV_NOTES.md`](./DEV_NOTES.md) 第 3.8 节登记的全部 16 类高频易错消息规则（如 `补29.8上机使用优惠卷扣网费了`、`再给补一张7折餐食券`、`包夜卷清除一下`、`@...@openim` 等）。
3. **严禁提交敏感与运行态文件**：`.env`、`browser_profile/`（银杏登录 Cookie）、`data/*.db`（真实客户消息日志）、`logs/`、`.venv/`、`PAUSE` 均已加入 `.gitignore`，切勿使用 `git add -f` 强行提交。
4. **切勿修改项目外的只读仓库**（如本机可能存在的外部银杏插件或日志查询目录）。

## 3. Windows 与本地大模型开发踩坑提示

- **PowerShell 5.1**：不要使用 `&&` 或 `||`，命令串联用 `;` 并检查 `$LASTEXITCODE`。
- **本地代理避坑**：若开发机开启了本地代理（如 `127.0.0.1:10808`），Python 访问 `127.0.0.1:8765` 或 `127.0.0.1:1234` 时务必使用 `httpx.Client(trust_env=False)`。
- **LM Studio 生命周期**：不要在一次性命令行中直接启动 `lms server start`（命令结束时子进程可能被回收）；请通过常驻控制台接口 `POST http://127.0.0.1:8765/api/local-llm/load`（或在控制台网页点击开关）加载/卸载 `qwen/qwen2.5-vl-7b`。关闭本地模型且无云端备用 Key 时，请同步停止影子监听，避免 `WinError 10061` 刷屏待人工队列。
- **企微抓屏**：`PrintWindow` 在企微窗口最小化到托盘或锁屏时会返回全黑画面，实机联调时保持企微主窗口可见（可不置顶）。

## 4. 常用开发与验证命令

```powershell
# 1. 创建虚拟环境并安装依赖（首次克隆后）
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\playwright.exe install chromium

# 2. 运行全量回归测试（提交代码前必跑）
.\.venv\Scripts\pytest.exe -q

# 3. 启动可视化控制台（http://127.0.0.1:8765）
.\.venv\Scripts\python.exe -m src.main --mode ui --host 127.0.0.1 --port 8765

# 4. 命令行检查配置 / 单条离线模拟 / 影子试跑
.\.venv\Scripts\python.exe -m src.main --mode check
.\.venv\Scripts\python.exe -m src.main --mode shadow
```

## 5. 双人 Git 协作规范

- 仓库保持为 **Private（私有）**，避免暴露内部门店清单与群白名单。
- 每次开发新需求或修 Bug 前先同步最新代码并拉取特性分支：`git pull origin main` → `git checkout -b feat/<短描述>` 或 `fix/<短描述>`。
- 提交前务必跑通 `.\.venv\Scripts\pytest.exe -q`，并在 `tests/test_live_shadow_regressions.py` 为新发现的实战边界案例补充回归测试。
- **共同开发记录必填**：每次完成功能开发、Bug 修复、规则变更或环境排坑后，提交前必须把对应的注意事项与变更记录追加写入根目录 [`DEV_NOTES.md`](./DEV_NOTES.md) 第 6 节，确保所有协作者和 AI 助手同步最新上下文。
- 修改 `config/settings.yaml` 或 `config/store_catalog.yaml` 时避免无意义的整文件重排，以免多人合并冲突；个人本机 ROI 坐标若与分辨率强相关，合并前先核对 `config/uia_selectors.yaml` 差异。
