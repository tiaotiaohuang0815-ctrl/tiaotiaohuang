# 项目开发注意事项与共同开发记录（`DEV_NOTES.md`）

> **团队强制约定（人工 & Antigravity 通用）**
> 1. **开工前先读本文档**：拉取最新代码后，请先浏览本文档的「业务规则红线」「避坑清单」和底部「共同开发变更记录」，避免踩重复的坑或破坏线上已验证规则。
> 2. **改完必须登记**：后续所有共同开发者（以及 Antigravity / 其他 AI 编程助手）在每次**新增功能、修复实战 Bug、调整风控/业务规则、扩充门店或发现环境坑点**后，**必须在提交代码前把对应记录追加填入本文档第 6 节《共同开发变更与踩坑日志》**，随代码一起提交并推送到 GitHub。

---

## 1. 安全红线与合规底线（不可违背）

1. **仓库必须保持 Private（私有）**：`config/` 中包含真实 VIP 售后群白名单、连锁门店清单与商户 ID，严禁设为 Public。
2. **严禁提交运行态与敏感文件**：`.env`（API Key）、`browser_profile/`（银杏后台登录 Cookie）、`data/*.db`（真实客户消息记录与记忆库）、`logs/`、`.venv/`、`PAUSE` 均已纳入 `.gitignore`，**严禁使用 `git add -f` 强行提交**。
3. **开发期默认保持三层影子安全态**：
   - `config/settings.yaml` 默认保持 `shadow_mode: true`、`shadow_skip_web_browser: true`、`dry_run_writes: true`；
   - 未经负责人明确确认，**严禁在多人开发机上关闭影子模式或同时对真实企微群发消息、对银杏生产后台做真实写入**（会导致重复补网费、重复发券或账号风控）。
4. **切勿修改项目目录外的只读仓库**（如本机可能存在的外部银杏插件或日志查询目录）。
5. **紧急熔断开关**：任何时候如需立即暂停所有自动处理，在项目根目录新建空文件 `PAUSE`，或在控制台网页点击「紧急暂停」。

---

## 2. 企业微信桌面端抓取与实机运行注意事项（Windows 5.0.16）

1. **UIA 限制与 ROI 校准**：
   - 本机企业微信 `5.0.16.6016`（`WeWorkWindow`）仅暴露 3 个顶层 UIA 节点，不暴露会话列表、消息区和输入框子控件；默认走 `visual_roi` + `PrintWindow` + OpenCV 红点检测 + RapidOCR。
   - 不同开发机分辨率/缩放 DPI 不同，如需本机实测抓屏，请运行 `.\.venv\Scripts\python.exe tools\calibrate_roi.py` 检查 `logs/calibration/roi_preview_*.png`；**合并代码前务必核对 `config/uia_selectors.yaml`，不要把个人电脑的屏幕坐标误提交覆盖主分支**。
2. **窗口状态硬要求（高频坑点）**：
   - `PrintWindow` 在**企微窗口最小化到托盘（`IsIconic=True, rect=(-32000,-32000)`）、锁屏、息屏或断开 Windows RDP 远程桌面**时，Windows 不再渲染窗口画面，会导致抓屏全黑或完全无新消息入库。
   - 实机联调/值守时：保持企微主窗口**非最小化**（可以被其他窗口遮挡，无需置顶），长期无人值守需独立常亮机 + VNC/ToDesk/向日葵等保持控制台会话的方式。
3. **外部群防抖与防吞单机制**：
   - 外部群支持**免 `@我`** 自动识别（先判消息载体类型，再两段式过滤同事/群机器人/寒暄词）。
   - `DebounceBuffer` 采用 **4 秒按发送人隔离分桶**（防止同事 4 秒内秒回「好了/收到」覆盖客户发送人导致吞单），并自动折叠同发件人 OCR 抖动重复行与同行左右倒序修复。
4. **生产发消息防风控要求（仅正式切生产时）**：
   - 必须使用独立机器与专用客服号（避免主号裸测）；
   - 开启发送前窗口标题强校验（`verify_header_before_send: true`）、处理完毕自动切回「文件传输助手」待机（防止漏检下一条未读红点）、频率限流与随机拟人延迟。

---

## 3. 银杏售后核心业务规则与实战避坑清单（来自 1,080+ 条真实群影子巡检）

### 3.1 通用复合工作流执行铁律
- 支持一句话内 1~N 步组合动作（如 `核销券 + 补网费`、`补网费 + 发券 + 改等级`、`扣积分 + 补网费`、`核销券 + 补发券`）。
- **扣除/核销前置铁律**：无论客户怎么倒着说，引擎强制将 **核销券 / 扣积分 / 扣网费** 排在最前，将 **补网费 / 发券 / 改等级** 排在后面。
- **前置失败立即熔断**：真实执行时若前置扣除/核销步骤失败、库存不足或触发写保护，立即中止后续所有步骤并转人工，绝不出现“券/积分没扣掉却先补了钱”。
- **核销金额一致性风控**：如「核销两张 50 券补 200」（`2×50=100 ≠ 200`）自动拦截转人工核实。

### 3.2 四条智能选券业务铁律（`src/brain/coupon_matcher.py`）
1. **核销/作废券（`yinxing_cancel_coupon`）**：按列精准模糊匹配客户已有券名（免疫 `2026` 等日期字段污染），**子门店优先并自动回退主连锁双池查询**。
2. **发放优惠券（`yinxing_issue_coupon`）**：**严格仅发子门店券**（不发主连锁券）；若候选券不止一张，默认优先发放**全区域**且在**使用期内**的可发放券，**排除限领/过期券**；没有合适券时转人工（最坏由人工在后台新建全区域时长券）。
3. **时长/时段券同义词与占位词过滤**：支持 `2小时/三小时/5小时`、`通宵/夜机/早包/早鸟/早机` 等常见关键词；过滤大模型偶发生成的占位券名（如 `1张券`）。
4. **换券复合句保护**：防止本地 7B 模型把“待补发的新券名”误填进“待核销的旧券名”，同时防止同会员 5 分钟去重误吞 `补通宵/补早鸟` 等不同短指令。

### 3.3 积分修改与「退回/返还积分」铁律（高危）
- 银杏网页版的「修改积分」框**只能填修改后的总积分整数**，不支持填 `+1500` 或 `-1000`。
- 系统通过 `points_delta` 先查询会员当前总积分再计算目标值（`compute_points_input`）。
- **实战血坑**：遇到「`25799688 扣掉果盘的卷退回 1500 积分`」，业务含义是**先核销果盘券，再把 1500 积分增量加回会员账户（`points_delta="+1500"`）**，**绝不能**当成 `target_points="1500"` 去直接覆盖清空老会员总积分！

### 3.4 「清空网费」完整流程（`yinxing_clear_netfee`）
- 必须把**本金与赠送余额一起清空**：先查询会员当前本金与赠送余额 → 执行清除本金并确认弹窗 `#ncj-cfm-ok` → 再通过补网费填入**负赠送金额**扣除全部赠送余额。
- 注意区分语义：「早场券清一下」属于**核销券**，不是清空网费。

### 3.5 「按小时补网费」处理规则
- 当客户说「加 1 小时网费 / 补 2 小时网费」但未提供具体元数时，**清空模型猜测金额，礼貌追问「需要补多少网费（元）」**（若同时缺 8 位会员 ID 则一并追问），既不瞎猜金额也不直接转人工丢单。

### 3.6 门店识别、连锁边界隔离与跨服务器消歧（当前 71 连锁 / 776 门店）
- **匹配优先级**：`精确别名(config/store_aliases.yaml) > 人工纠偏记忆(SQLite) > 连锁实景清单(config/store_catalog.yaml：正文 > 群昵称 > 群标题)`。
- **跨服务器迁移消歧**：同一连锁在不同服务器都有记录时，优先选择**当前在线门店数最多的活跃主服**。
- **严禁误选连锁总店空壳**：多门店大群缺少分店线索时，严禁选中总店/主连锁空壳记录（`is_chain_hq_store`，含 `<城市><品牌>` 总店），大模型封闭式门店兜底亦严格剔除停用店与总店空壳。
- **严格坚守连锁边界（严禁跨连锁跳店）**：凡是群内发送人备注在**当前群所属连锁清单**内无明确匹配的（例如酷玩群里旧备注「绿道电竞虎猫店」实际对应酷玩下「云小样电竞东湖店 73703/74519」），**严禁跨连锁去套其他连锁的同名门店**，一律拦截转人工，由人工核实后再决定是否写入长期记忆。

### 3.7 高危硬拦截与反误判守卫清单
- **`(不补网费)` 群硬拦截**：群标题包含 `不补网费` 时，硬拦截所有 `yinxing_netfee_adjust` 转人工。
- **高风险敏感请求拦截**：退款（`退...款`、`退一下...充值/台球费/押金`）、赔偿/投诉/举报/律师/12315 等敏感词、跨店/跨号转移、`抵扣券改通用`、`核销所有券`、单笔 `abs(money) > 2000`、天价粘连数字（如 `2648041810`）一律拦截转人工。
- **裸 8 位 ID 守卫**：无截图且正文仅含纯数字会员 ID、无任何业务动词时，转人工确认，不瞎追问网费金额。
- **格式防误判**：
  - 代金券格式（如 `99代600` / `99.代600`）防误判为补网费；
  - 不带「券/张」的 `撤销130` 防误判为作废券；
  - 8 位会员 ID 严格使用边界正则 `(?<!\d)\d{8}(?!\d)`，防止把群昵称里的 11 位手机号截断为 8 位会员 ID；
  - 双会员/多会员（如 `26087832.26142612`）与多行分 UID 必须全部展开，防漏人或串号。

### 3.8 群内高频易错消息总表（修改正则 / Prompt 前必看！）

以下均来自真实外部群 1,080+ 条影子日志，**任何新改动都不能破坏以下任意一条已验证行为**（全部已有单元测试锁定在 `tests/test_live_shadow_regressions.py`）：

| 编号 | 真实群原文样例 | 易错/常见误判 | 正确处理规则 | 核心防线位置 |
|---|---|---|---|---|
| 1 | `26009791补29.8上机使用优惠卷扣网费了` | 贪婪匹配成发券「29.8上机使用优惠券」 | 识别为**补网费 `29.8` 元**（后半句是原因说明） | `composite.py` `issue_re` + Correction C |
| 2 | `顾客包宿券忘记点使用补两个小时网费59.6` | 匹配「补两个小时」误发 `2小时券` | 识别为**补网费 `59.6` 元**（含「网费+具体元数」） | `composite.py` `dur_coupon_re` 负前瞻 + `netfee_add_re` |
| 3 | `补一个小时网费吧加上正好包夜了` | 猜成 `1元` 网费或直接转人工丢单 | 清空猜测金额，**群内礼貌追问「网费金额」** | `composite.py` `sanitize_action_fields` |
| 4 | `再给补一张7折餐食券` | 把 `再给` 当动词导致券名变成「补一张7折餐食券」 | 正确剥离复合动词，发券 **`7折餐食券 x1`** | `composite.py` `issue_re` |
| 5 | `25799688扣掉果盘的卷退回1500积分` | 漏核销果盘券 + 把 1500 当 `target_points` 覆盖总积分 | **`[1/2]` 核销果盘券 → `[2/2]` 积分增量 `+1500`** | `composite.py` `pts_add_re` + 强制补合取消券 |
| 6 | `25083605补30停车费2次` | 盲目补 30 或瞎乘 60（单次/合计歧义） | **拦截转人工核实总额** | `composite.py` `validate_composite_risk` |
| 7 | `这个哥刚才充的29网费...还能退吗` / `这个退一下` | 绕过「退款」敏感词，误补 `+29` 或扣 `-500` | **0ms 预筛命中退款正则，直接转人工走退单** | `classifier.py` `REFUND_REQUEST_RE` |
| 8 | `这个会员码的包夜卷清除一下` / `把id26503626早场卷清一下` | 误判成 `yinxing_clear_netfee` 清空网费 | 识别为 **核销券 `包夜券` / `早场券`** | `composite.py` `cancel_suffix_re` + Correction M |
| 9 | `26087832.26142612帮忙补个包夜` | 漏发第 2 位会员（省略数字量词「补个」） | 自动补全并展开为 **2 步分别发「包夜券」** | `composite.py` `pkg_coupon_re` + 单行多 UID 回填 |
| 10 | `26035813扣一张饮品券\n26002580核销3张50卷补150` | 两行不同会员互相串号 | **多行分 UID 逐行独立解析**，绝不串号 | `composite.py` `_has_multiline_distinct_uid_rows` |
| 11 | `@张珂25880892补200\n@张25880892补200` / `2648041810网费` | OCR 抖动合并导致双倍补钱或天价 `2648041810` | 防抖行去重 + `deduplicate_actions` + `>2000` 拦截 | `wecom_uia.py` + `composite.py` |
| 12 | 客户发补网费，同事 2 秒内秒回 `好了` | 防抖合并覆盖发送人为同事，吞掉客户单 | **`DebounceBuffer` 按发送人隔离分桶** | `wecom_uia.py` `_same_sender_bucket` |
| 13 | `龙华百佳华曾慧琳` / 酷玩群内 `绿道电竞虎猫店` | 误命中 `坂田百佳华` 或跨连锁跳到绿道 `67755` | 剥 `[商业区]` + 严格连锁边界，不匹配一律转人工 | `store_catalog.py` + `store_resolver.py` |
| 14 | `24811030` / `17号ID28755304`（无截图纯 ID） | 7B 误判补网费并回复「麻烦补充网费金额」 | **裸 ID 守卫直接转人工确认** | `router.py` 裸 ID 守卫 |
| 15 | `@25984982247364827@openim` / `乌市小炸电竞` | 企微内部 OpenIM 提及或纯昵称回显触发 7B | **0ms 预筛静默忽略** | `composite.py` `KNOWN_AT_MENTION_RE` + `classifier.py` |
| 16 | `(不补网费)【VIP】【广州桔上电竞】售后群` | 自动补网费 | **群标题硬策略拦截转人工** | `router.py` `不补网费` 守卫 |

---

## 4. 本地大模型、Windows 环境与调试踩坑

1. **本地视觉模型选型与显存控制**：
   - 推荐本地部署 **LM Studio + `qwen/qwen2.5-vl-7b`**（支持直接读取客户截图中的 8 位会员 ID，支持控制台一键加载/卸载释放显存）。
   - 切勿在一次性命令行里直接跑 `lms server start`（命令退出时 Windows Job Object 可能顺带回收后台服务进程）；统一通过常驻控制台页面右上角开关或 `POST http://127.0.0.1:8765/api/local-llm/load` 启停。
   - `local_reserved` 通道已移除不兼容的 `response_format` 参数，避免首次 400 重试拖慢速度；由于 7B 模型偶发字段幻觉，**不要删掉 `src/brain/composite.py` 和 `src/brain/router.py` 中的确定性纠偏与风控兜底**。
2. **本地代理避坑**：
   - 若开发机开启系统代理（如 `127.0.0.1:10808`），Python 访问 `127.0.0.1:8765` / `127.0.0.1:1234` 时务必使用 `httpx.Client(trust_env=False)`；
   - 使用 GitHub CLI (`gh`) 时若连接超时，先设置 `$env:HTTP_PROXY="http://127.0.0.1:10808"; $env:HTTPS_PROXY="http://127.0.0.1:10808"`。
3. **PowerShell 5.1 语法**：不要用 `&&` 或 `||`，改用 `;` 并检查 `$LASTEXITCODE`。
4. **关闭本地模型时请顺手停止监听（重要运维坑点）**：
   - 若你只启用了本地 `local-lmstudio`（没有填云端备用 API Key），在控制台点 **「关闭本地模型 / 释放显存」** 后，**务必顺手点「停止监听」**；否则后台影子监听仍会继续抓消息，每条无法预筛的消息都会因为 `WinError 10061` 失败而涌入「待人工介入队列」造成刷屏！
   - 另外，点击控制台开关关闭本地模型会改写 `config/settings.yaml` 中 `local-lmstudio.enabled: false`，提交代码前记得检查 `git diff config/settings.yaml`，不要把个人临时关闭状态误提交到 `main`。
5. **查看影子模式拟操作记录与可视化操作流**：
   - 启动控制台：`.\.venv\Scripts\python.exe -m src.main --mode ui --host 127.0.0.1 --port 8765`
   - 浏览器打开 `http://127.0.0.1:8765` → 左侧点击 **「◉ 影子实况与操作流」**（或在「总览」页点击「打开可视化操作流 →」），即可实时查看每条群消息的 **「① 企微收件 → ② 门店定位 → ③ 银杏拟操作（含多步复合流程） → ④ 拟回复预览」**，并一键展开 **银杏后台逐行模拟执行步骤**（含 `is_final_submit` 写保护拦截点与 5 秒无闪烁自动刷新）。

---

## 5. 多人共同开发分工建议与提交流程 Checklist

### 5.1 推荐模块分工与高冲突文件保护（避免多人改同一文件撞车）
- **模块解耦边界**：
  - 企微抓屏 / OCR / 防抖：`src/listener/`（改动后必跑 `pytest tests/test_listener_and_shadow.py tests/test_live_shadow_regressions.py`）
  - 语义预筛 / 复合动作 / 选券 / 门店匹配 / 风控：`src/brain/`（改动后必跑全量 `pytest`，严禁删除已有确定性纠偏规则）
  - 银杏 Playwright 网页自动化：`src/web_actions/` + `config/action_flows.yaml`（必须保持 `dry_run_writes` 守门）
  - 可视化控制台前后端：`src/web_ui/`（纯 UI/接口改动互不影响底层引擎）
- **4 个高冲突配置文件协同约定**：
  1. `config/store_catalog.yaml`：**只做增量追加或定点修订，不要整文件重排**，严禁添加会与同连锁其他门店冲突的短别名（例如曾导致龙华百佳华错配到坂田百佳华的泛别名 `百佳华`）。
  2. `config/settings.yaml`：不要把个人本机临时关闭 `local-lmstudio` 或临时关闭 `shadow_mode` 提交到 `main`；密钥永远只放在本地 `.env`（已被 `.gitignore` 忽略）。
  3. `config/uia_selectors.yaml`：不同电脑分辨率/DPI 差异大，个人微调过的坐标不要覆盖 `main`。
  4. `DEV_NOTES.md`：第 6 节日志固定按**最新记录追加在最上方或最下方同一约定位置**，减少合并冲突。

### 5.2 每次提交代码前 Checklist

每次提交代码前，请逐项核对：
- [ ] 开工前已 `git pull origin main` 并切出独立分支（`feat/<短描述>` 或 `fix/<短描述>`）；
- [ ] 已运行 `.\.venv\Scripts\pytest.exe -q` 且全部通过；
- [ ] 若修复了新的线上边界案例，已在 `tests/test_live_shadow_regressions.py` 补充回归用例；
- [ ] 已检查 `git status`，确认未包含 `.env`、`data/`、`logs/`、`browser_profile/` 及个人屏幕 `uia_selectors.yaml` 误改；
- [ ] **已将本次改动的关键注意事项 / 规则变化追加写入下方《共同开发变更与踩坑日志》**。

---

## 6. 共同开发变更与踩坑日志（请按时间倒序或顺序持续追加）

> **登记模板（复制填写）**：
> ```markdown
> ### YYYY-MM-DD | <开发者 GitHub 名> | <简短标题>
> - **改动范围**：涉及的文件或模块
> - **新增规则 / 注意事项**：其他开发者和 AI 必须知道的约束、配置变更或踩坑点
> - **验证情况**：`pytest` 结果 / 影子或实机验证结论
> ```

### 2026-12-21 | tiaotiaohuang0815-ctrl | 「影子实况与操作流」页新增多维快速筛选、安全分类清空与勾选批量操作栏
- **改动范围**：`src/storage/db.py`、`src/web_ui/{server.py,static/{index.html,styles.css,app.js}}`、`tests/test_shadow_batch_and_filters.py`。
- **新增规则 / 注意事项**：
  - **多维快速筛选**：`GET /api/shadow-feed` 新增 `subfilter`（`dry_run_brake` 实机刹车待提交 / `store_ambiguous` 门店歧义 / `image_check` 待人工核图 / `risk_or_inquiry` 风控查询非自动 / `fast_rule` 0ms快通道 / `llm_offline` 模型离线报错）、`intent`（按业务意图/复合流）与 `since_minutes`（15分/1小时/3小时/今天），外加一键「↺ 重置筛选」；
  - **安全分类清空**：新增 `POST /api/shadow-feed/clear`，支持一键归档全部待处理人工、清空静默忽略、清空模型离线报错、清空转人工/推演历史或清空全部影子历史——**所有清空操作均严格保留 `learned_memories` 长期记忆表**；
  - **勾选批量操作**：每张卡片左上角增加复选框，吸顶批量操作栏支持「☑ 全选本页 / 取消勾选」「✓ 批量标记完成」「✕ 批量忽略此类(建记忆)」「🔇 批量忽略发件人」「🚀 批量确认提交银杏（仅对勾选中的实机刹车单生效）」「🗑️ 批量删除」；勾选期间自动暂停 5 秒刷新防止勾选项丢失。
- **验证情况**：新增 `tests/test_shadow_batch_and_filters.py` 全部通过，Chrome 真实页面点验多维筛选芯片、全选本页（26 条高亮蓝框+暂停刷新）、取消勾选全部正常。

### 2026-12-21 | tiaotiaohuang0815-ctrl | 多群（62+ 群 / 77 连锁 / 908 门店）高并发处理效率 4 项硬优化
- **改动范围**：`src/listener/wecom_uia.py`、`src/brain/classifier.py`、`src/ops/local_llm.py`、`tests/test_catalog_auto_sync.py`。
- **新增规则 / 注意事项**：
  - **像素差分增量扫屏**：`_poll_passive_shadow` 分别对 `chat_header` / `message_area` / `session_list` 做 0.2ms 降采样灰度 L1 差分，未变动区域直接跳过 RapidOCR（每 30s 强制全扫兜底），空闲单轮扫屏从 **5.90s → 0.152s（提速 39 倍）**；
  - **0ms 确定性快通道（`provider="fast_rule"`）**：纯文本且含 8 位会员 ID、无歧义词/截断/人工覆盖记忆的清晰银杏写操作（如 `26001386补20网费`、`25864052核销两张50券补100`、`26001386重置请客`）直接 1ms 放行执行，跳过 15~22s 本地 7B GPU 排队，把 RX 6650 XT 8GB 显卡算力专留给条码识图与模糊口语；
  - **0ms 预筛扩充**：修复 `图片】` 错字（曾烧 76s GPU）、`【VIP】【XX 售后群` 漏闭括号、`尚阳[图片]` 2 字昵称、以及 `谢谢[抱拳]` 内联表情剥离、入群系统通知、`同意一下`/`提成`/`券用不了`/`这个咋弄`/超短上下文片段（如 `矿山路店`）的 0ms 直分流；
  - **LM Studio 单槽显存保护**：`start_and_load` 自动卸载重复 `:2` 实例并强制 `--parallel 1`，防止 8GB 显存分配 4 份 KV 缓存溢出到内存，暖态响应提速 32%（`3.21s → 2.19s`）。
- **验证情况**：全量 `94 passed` 回归通过，62 群 / 77 连锁 / 908 门店实机连续运行零积压。

### 2026-12-21 | tiaotiaohuang0815-ctrl | 新增「全自动门店清单与在线状态同步引擎」与企微免点击扫群一键纳管
- **改动范围**：`src/ops/catalog_sync.py`（新增）、`src/brain/{store_catalog.py,router.py}`、`src/pipeline.py`、`src/listener/wecom_uia.py`、`src/web_ui/{server.py,static/{index.html,app.js}}`、`tests/test_catalog_auto_sync.py`。
- **新增规则 / 注意事项**：
  - **三层全自动闭环**：
    1. **首条消息零配置自动建链（`<5ms`）**：`BusinessBrain.process` 遇到未绑实景表的新白名单群，立即从本地全量缓存 `data/yinxing_stores_cache.json`（12,329 店）自动匹配同城/同服门店建链并快速探测在线状态，立刻命中精确 `mch_id`；
    2. **后台定时全自动同步（默认每 6 小时）**：`AutopilotPipeline.run_forever` 后台守护线程定期拉取银杏全量门店、为存量 73+ 连锁与联盟子品牌自动补齐新开/迁服分店（保留人工别名与停用标记）、批量刷新全量在线/离线状态并内存热重载；
    3. **高速 Cookie 直连 + 按服务器 20 店小批并发隔离探测**：首次同步自动缓存 `data/yinxing_session_cookies.json`，后续后台同步与在线探测全部走纯 HTTP 不启动 Chromium、不抢占实机 `browser_profile/`；按 `server_id` 分组 20 店/批 + 12 并发隔离，避免单个停用老服超时拖垮全量探测；
  - **控制台「门店识别与别名」页顶部新增同步引擎卡片**：支持一键全量同步、**「📋 查看已同步的群」**（总览全部精确白名单群与 73 条实景连锁的绑定/在线状态，支持筛选、搜索、一键定位连锁与补建实景表）、**「🖐️ 手动滑动实时录制扫群」**（`POST /api/store-catalog/manual-scan/{start,status,stop}` 每 0.32s 后台静默抓屏，用户在企微亲手滑动并确认边界，滑完即出全量去重列表）、**「🎯 框选企微滑动范围」**、以及自动多屏滚轮扫群（默认 10 格柔和步幅防跨屏漏群；取消盲目 0.91 模糊去重防止误并同连锁 `一店/二店`；防顶部截断预览行吞掉单店群名）；左侧连锁清单默认折叠前 8 条并支持全局搜连锁/门店/商户 ID，扫群结果提供全选/全选未纳管/取消勾选/清空列表。
- **验证情况**：核心新增与全量实机回归测试全通过（`test_catalog_auto_sync` + `test_live_shadow_regressions` 19 passed），实机同步 **73 连锁 / 884 门店（656 在线 / 172 离线）**，Chrome 端到端 UI 验收 0 报错。

### 2026-12-21 | tiaotiaohuang0815-ctrl | 人工处理升级为「写正确指令 → 实时预览 → 建记忆并一键重新识别执行」一站式闭环
- **改动范围**：`src/web_ui/{server.py,static/{app.js,styles.css}}`、`src/storage/db.py`、`tests/test_colleague_duty_and_quick_replies.py`。
- **新增规则 / 注意事项**：
  - 新增 `POST /api/human-queue/{item_id}/reprocess`（支持 `execute_mode`: `preview` / `brake` / `execute`），在「影子实况与操作流」行内快捷抽屉与「人工处理与自动记忆」页双端接入 **「✍️ 写出正确处理方式 / 修正指令」** 输入框；
  - 修改指令或点选候选门店/意图时自动触发 0ms 实时识别预览（展示识别门店、银杏动作参数、缺失字段及对应常用回复话术）；
  - 点 **「🔄 建记忆并重新识别填表（先刹车）」** 即保存长期记忆并在银杏实机填表刹车更新截图；点 **「🚀 建记忆并重新识别直接执行」** 即建记忆 + 银杏真执行 + 返回对应常用话术（带一键「📋 复制话术」按钮），彻底告别“标完还要手动去银杏做一遍”。
- **验证情况**：新增 `test_human_queue_reprocess_preview_brake_and_execute` 及 UI 实机验收全通过。

### 2026-12-21 | tiaotiaohuang0815-ctrl | 新增多同事值班防重复（归属重庆玩吧回复好了即中止）与可视化可编辑「操作完成常用回复话语库」
- **改动范围**：`src/brain/colleague_duty.py`（新增）、`src/brain/{store_resolver.py,classifier.py,router.py}`、`src/listener/wecom_uia.py`、`src/storage/db.py`、`src/pipeline.py`、`src/config.py`、`config/{store_aliases.yaml,replies.yaml}`、`src/web_ui/{server.py,static/{index.html,app.js,styles.css}}`、`tests/test_colleague_duty_and_quick_replies.py`。
- **新增规则 / 注意事项**：
  - **多同事值班协同（归属「重庆玩吧」回复「好了」即中止防重做）**：
    1. **三层同事识别**：预置「重庆玩吧」全部值班同事名单（含 `许太仁`、`李博文`、`李浩翔`、`TM玩吧-*`、`谭伟`、`陈睿`、`黄龙`、`柯云枫`、`李柏林`、`刘林`、`向航`、`夏申奥`、`张珂`、`张坤`、`赵淇`、`郑郝`、`小齐-15823245716`、`谢继-18580096622`、`会咬人的兔`），并在企微展开右侧「群成员」面板时自动 OCR 发现 `重庆玩吧 >` 下新增同事并持久化到 `data/discovered_colleagues.json`；
    2. **四重防重做拦截**：(a) 4 秒防抖窗内检测到同事回复 `好了/已补/已发/改好了/OK` 等完成词，立即清空同群待处理客户消息；(b) 本地 7B 推理完即将打开银杏浏览器前再次静默实景抓屏复核，同事若已抢先回复立刻中止绝不重复补扣；(c) 正式模式点击发送前再做最后一次复核；(d) 同群近 10 分钟未处理的待人工/刹车队列自动归档为 `colleague_handled`；
  - **操作完成后可编辑「常用回复话语库」**：
    1. 在 `config/replies.yaml` 新增 `quick_phrases`（按动作意图 + 网费正负细分）与 `global.use_quick_phrases` / `quick_phrase_strategy`（支持 `first` 固定第一条 / `rotate` 顺序轮换 / `random` 随机抽取）；
    2. 支持纯口语（如 `好了`、`补好了`、`券发好了`、`改好了`）及可选变量（`{uid}`、`{money}`、`{abs_money}`、`{coupon_name}`、`{coupon_keyword}`、`{target_level}`、`{store_name}`、`{summary}`）；
    3. 控制台「回复逻辑与规则」页顶部新增两个可视化编辑卡片（含「一键极简口语风」/「带会员ID核对风」切换、实时发送预览、同事名单与判定词标签管理），保存即生效。
- **验证情况**：新增 `tests/test_colleague_duty_and_quick_replies.py` 与全量 `pytest -q` 全部通过，控制台可视化页面与实机监听进程已热更新重启上线。

### 2026-12-21 | tiaotiaohuang0815-ctrl | 晚高峰实机刹车第 10/11 轮巡检 9 项实战加固（防多店群误选总店/俱乐部、粘连 UID+小数金额拆解、引用作废、侧栏截断防抖）
- **改动范围**：`src/brain/{store_catalog.py,composite.py,classifier.py,router.py}`、`src/storage/db.py`、`src/listener/wecom_uia.py`、`tests/test_live_shadow_regressions.py`。
- **新增规则 / 注意事项**：
  - **多门店连锁防误选旗舰/俱乐部硬守卫（`#1516` P0）**：`临沂未来电子竞技`（brand=`未来电竞`）下发件人 `河东音说店QQ` 曾因 `未来电子竞技 != 未来电竞` 绕过群名回退守卫，误选 `59740 未来电子竞技俱乐部`！现已加固三重防线：(1) `group_query_is_chain_brand` 归一化 `电子竞技→电竞` 并比对短品牌；(2) 正文/昵称一旦显式含分店线索（如 `河东音说店`/`虎猫店`），严禁回退 `source="group"` 按群标题挑店；(3) 4~6 字复合分店名追加前 2 字行政区核心词兜底（`河东音说`→`河东` 唯一命中 `73067 未来电竞（河东吾悦广场店）`，多店同区自动 `ambiguous`），并新增 OCR 纠偏 `音说→吾悦`；
  - **8 位 UID 与小数金额粘连拆解（`#1517`）**：`2614546214.8网费谢谢` 自动拆分为 `uid=26145462, money=14.8`（不误伤 16 位双 UID 连写）；同时 `sanitize_action_fields` 剔除 7B 误填的非数字 `money`（如 `"谢谢"`）；
  - **企微引用作废解析（`#1462`）**：`万达店-小琳：\n25864279补一张4小时大厅包时卷\n把这个卷作废掉` 直接收敛为单步 `yinxing_cancel_coupon(uid=25864279, coupon_keyword=4小时券)`，严禁重发被引用券或抽成垃圾词 `个券`；
  - **绑错微信号直转人工（`#1446`）**：`28995051绑定错微信号，余额需要补回` 走 `INQUIRY_ESCALATE_RE` 0ms 直转人工；
  - **侧栏截断防抖 & 防编造假券名（`#1520/#1529`）**：`StateStore.has_recent_similar_message` 新增同 UID 截断前缀去重（`...五杀奖..` 与 `...五..` 5 分钟内合并），`router.py` 拦截 7B 把截断尾巴 `无畏契约五..` 编造成 `yinxing_issue_coupon("无畏契约五")`；
  - **OCR & 噪声补齐**：泛化 `【新[通骊霾缅]*电竞` → `【新疆*电竞`（修 `#1525 新通玖伍电竞`）、`】后群$` → `】售后群`（修 `#1413`）、`【VIP ` 补闭合 `】`，并在 `prefilter` 0ms 忽略纯聊天时间戳（`12/2120:22:43`）。
- **验证情况**：全量回归通过，重启全量白名单实机刹车监听并实景验证 `五杀奖励` 自动补 `10` 元网费、`光明店`/`鹏瑞利店` 精准填表刹车截图。

### 2026-12-21 | tiaotiaohuang0815-ctrl | 落地 7 张实战反馈图对应的 8 条业务新规（游戏奖励默认补10、区域券自动降级全区域、发券全量兜底、@旋转牛马按机器人忽略等）
- **改动范围**：`src/brain/{classifier.py,router.py,composite.py,coupon_matcher.py}`、`src/web_actions/flow_runner.py`、`tests/{test_live_shadow_regressions.py,test_composite_workflows.py}`。
- **新增规则 / 注意事项**：
  - **图 1 上**（`26226165探探糖238@许太仁`）：新增 `<8位UID> <2~8字渠道/活动名><金额>` 简写补网费识别（自动填 `money="238", remark="探探糖"`）；
  - **图 1 下**（`@A玩吧旋转牛马28702185补`）：凡正文含 `@玩吧旋转牛马` / `@A玩吧旋转牛马` 一律 **0ms 按机器人静默忽略**；
  - **图 2**（发券搜索优化）：扩展早机系（`早场/上午/早`）、夜机系（`夜场/夜`）、时长系（`小时`）、饮品系（`饮品/饮料/水吧/奶茶/咖啡/饮`）渐进词，全部关键词未命中时追加一次空关键词 `""` 拉取子门店全量可发券本地筛选，杜绝因命名略有差异漏搜；
  - **图 3**（`(不补网费)广州桔上电竞`）：已取消对群名含 `不补网费` 的硬拦截，该群恢复正常补扣网费；
  - **图 4**（区域券降级全区域）：客户指定区域（如 `4小时大厅包时券`）时按 **Tier 4 精确区域 > Tier 3 显式全区域/全场/通用 > Tier 2 无区域限制通用券（如 `4小时上网券`）** 优先选券，仅拒绝冲突区域（如要大厅不发包间）；
  - **图 5**（`25864052 核销一张100补20`）：取消复合核销券面额必须等于补网费金额的硬拦截，按客户明确要求顺序执行；
  - **图 6**（`百万撤离奖励没到账，麻烦补一下`）：游戏奖励（百万撤离/出红/五杀/吃鸡/游戏奖励等）未写明金额时默认补 **10 元网费**，严防把“百万”误算成 `100000`/`1000000`；
  - **图 7**（`25970452\n24810057各核销一张饮料券`）：多行裸 8 位 UID 自动继承相邻行共享动作，并大幅扩充饮品类关键词族（饮品/饮料/自制饮品/水吧/奶茶/咖啡/果茶/可乐等）供核销与发券双端匹配。
- **验证情况**：全量 `pytest -q` 全部通过（含 `test_round9_user_7_screenshots_business_rules`），全量刹车监听热重启上线。

### 2026-12-21 | tiaotiaohuang0815-ctrl | 新增 4 大银杏工具页工作流、实机刹车确认闭环与 6144 本地上下文升级
- **改动范围**：`src/config.py`、`src/web_actions/{flow_runner.py,browser.py}`、`config/{action_flows.yaml,replies.yaml}`、`src/brain/{composite.py,classifier.py,memory.py,router.py}`、`src/ops/local_llm.py`、`src/web_ui/{server.py,trace_builder.py,static/{index.html,app.js}}`、`tests/test_yinxing_workflows.py`。
- **新增规则 / 注意事项**：
  - **新增 4 个 `?page=工具` 工作流**（已同步接入复合多步解析、扣减优先排序、人工记忆、可视化追踪与控制台编排器）：
    1. `yinxing_clear_treat`（`删除未使用的请客关联`，无二次确认弹窗）；
    2. `yinxing_unbind_member`（`解绑`，带 `window.confirm`，已隔离防误命中「清除美团绑定/抖音绑定」）；
    3. `yinxing_clear_deduct_coupons`（`清零抵扣券`，一键清全部抵扣券，带 `window.confirm`）；
    4. `yinxing_select_clear_deduct_coupons`（`选择清除` 抵扣券弹窗，新增 `select_yinxing_deduct_coupons` 步骤自动读取 `.chk-list .chk-item` 并按可选 `deduct_keyword` 精准勾选，提交前点击 `#ncj-do-clear-sel` 刹车截图供人工核对）；
  - **本地 LM Studio 默认上下文升级至 `6144`**：11 个工作流全开时 System Prompt 接近 4000 tokens，默认 `context_length` 已上调至 `6144`（若显存已加载旧 `4096` 实例会自动卸载重装），避免 `exceed_context_size_error`；
  - **实机填表刹车确认闭环**：支持 `shadow_skip_web_browser=false` + `dry_run_writes=true` 在控制台卡片直接展示银杏已填好表单的实时截图，点「🚀 确认无误 · 立即真提交到银杏」后由 `POST /api/human-queue/{id}/confirm-execute` 临时放行真提交；`PlaywrightExecutor` 在刹车模式完成后自动释放 `browser_profile/` 锁防冲突；
  - **企微垂直分栏线自动吸附防左边缘漏字**：`WeComListener._detect_vertical_pane_dividers` 动态检测企微 1px 垂直分栏边框，自动对齐 `session_list` / `chat_header` / `message_area` 左右边界，彻底杜绝窗口缩放或拖动分栏后将 `万象店戴炳林` 裁成 `象店戴炳林`、`天河新天地店` 裁成 `河新天地店` 的左边缘切字问题；同步放宽 `_is_sender_header_line` 左边距阈值至 `32px` 并扩展 `重置一下请客` 口语匹配 `yinxing_clear_treat`；
  - **晚高峰实机刹车首轮巡检 6 项硬修（P0 级）**：
    1. 修复 `wecom_uia.py` 缺失 `CarrierType` 导入导致全量群会话列表扫屏异常；
    2. 修复 `yinxing_update_level` 的 `wait_selector` 等待 `<option data-gp>` 用了 `state="visible"` 必超时的 Playwright 坑（`<option>` 在收起 `<select>` 内永远是 hidden，已自动切换 `state="attached"`）；
    3. 修复银杏网页 `loadStores()`（12,329 店异步加载）竞态：`_execute_select_yinxing_store` 先等 `#ncj-store-table tbody tr[data-idx]` 就绪再填 `mch_id`，且 `disambiguate` 在查精确 `explicit_mch_id` 未命中时严禁回退模糊命中总店（杜绝 `61412 华强广场店` 误选到 `36047 星美电竞` 总店）；
    4. 聊天区 `>=54px` 纵向断层自动拆块（防漏识淡灰同事抬头把 `好了` 粘到上一条客户消息重跑）、当前窗口与左侧列表归一化去重、恢复 `李博文;好了` 分号错字 0ms 忽略、左侧截断尾部如 `@A玩吧旋转牛马28702185补` 转人工防误追问，并补齐 `反/返20网费` 确定性解析；
  - **晚高峰第 2 轮巡检 4 项高危防幻觉加固**：
    1. **上下文旧 UID 串号硬防火墙**（`#1357`）：当消息正文明确含 8 位会员 ID（如 `26036161扣两张50的卷补100`）时，`sanitize_action_fields` 严格剔除大模型从 `recent_context` 误抄来的上一位客户 UID（如 `26012825`），杜绝跨客户错扣/错补；
    2. **附带整屏截图的 `好了/谢谢` 0ms 拦截**（`#1361`）：当前打开窗口附带 `image_bytes` 时，纯文本寒暄/确认词（非 `[图片]`）仍走 0ms 预筛忽略，防止触发视觉模型把上方历史聊天当新单；
    3. **大模型选店决胜接地校验**（`#1366`）：`BusinessBrain._tiebreaker_pick_is_grounded` 校验大模型单选的门店分店名/别名必须与发件人/正文存在字面或读音关联，拦截 7B 把未入库门店（如 `a电竞娱乐综合体七月`、`飞燃电竞`）瞎猜成 `致远网吧-智盈电竞(65765)`；
    4. 补齐 OCR 纠偏：`新缅 → 新疆`、`南宁能熊猫 → 南宁熊猫`、`南冷汇佳 → 南岭汇佳`。
- **验证情况**：全量 `pytest -q` 全部通过，本地 `qwen/qwen2.5-vl-7b (ctx=6144)` 11 工作流实测通过。

### 2026-12-21 | tiaotiaohuang0815-ctrl | 打通两段式视觉识图读号、查询排查直转人工、多选复合意图与系统 Chrome/Edge 降级
- **改动范围**：`src/listener/wecom_uia.py`、`src/brain/classifier.py`、`src/brain/router.py`、`src/brain/memory.py`、`src/storage/db.py`、`src/web_actions/browser.py`、`src/ops/listener_manager.py`、`src/web_ui/{server.py,trace_builder.py,static/*}`、`tests/`。
- **新增规则 / 注意事项**：
  - **两段式视觉识图读号**：本地 7B（4096 上下文）直接把 3,500-token 动作大 Prompt + 1,000-token 图片一次喂入会触发 `4317 > 4096` 溢出错或 JSON 截断！现改为先跑 ~150-token 轻量视觉前置读号提取 `uid + has_image_bubble`，再跑纯文本主路由，实测可从条码图精准读出 `26475288`；
  - **聊天区同发件人图文合并 & 防盲目追问会员 ID**：聊天区连续同发件人「图片+文字」自动合并并附带截图；若客户发了手机长截图但企微缩略图过小不可读，或无打扰被动扫屏仅见左侧列表 `[图片]` 未点进窗口，均**严禁追问“请补充8位会员ID”**，直接转人工核图；
  - **查询排查类 0ms 直转人工**：`查一下这个卷核销到谁的账户了` 等查询去向/流水类消息 0ms 拦截转人工（`INQUIRY_ESCALATE_RE`），防止误判成 `yinxing_cancel_coupon` 作废券；
  - **原地快捷处理 & 多选复合意图**：影子实况卡片直接内嵌快捷处理与多选复合流意图选择器（`yinxing_cancel_coupon+yinxing_update_level`），后端记忆与路由已全链路支持复合意图存储与召回；
  - **Playwright 浏览器自动降级**：`launch_persistent_chromium` 优先用 Playwright Chromium，未安装时自动无缝改用本机 Chrome/Edge（共用独立 `browser_profile/`）。
- **验证情况**：核心回归与实景条码图端到端本地视觉验证全部通过。

### 2026-12-21 | tiaotiaohuang0815-ctrl | 升级「影子实况与操作流」全链路可视化看板
- **改动范围**：`src/web_ui/trace_builder.py`、`src/web_ui/server.py`、`src/storage/db.py`、`src/pipeline.py`、`src/web_ui/static/{index.html,styles.css,app.js}`、`tests/test_web_ui_and_flows.py`。
- **新增规则 / 注意事项**：
  - 新增 `GET /api/shadow-feed` 结构化回放接口与统一 `build_trace_view` 规范化器，批量关联 `processed_messages` 与 `audit_logs`，同时统一赋能「影子实况与操作流」Tab、总览页最新 3 条预览与模拟沙盒结果区；
  - 支持 4 阶段横向可视化流程图、多步复合流顺序编排卡片、双栏紧凑版银杏后台 Playwright 逐行模拟步骤展开（保留 5 秒自动刷新时的手动展开状态）、一键筛选多步复合流及隐藏历史 `WinError 10061` 离线报错。
- **验证情况**：`pytest -q` 全量 `74 passed`，内置浏览器实机验收 0 控制台报错、0 网络错误。

### 2026-12-21 | tiaotiaohuang0815-ctrl | 补齐第 8 轮 320 条易错消息加固与团队协作总表
- **改动范围**：`src/brain/composite.py`、`src/brain/classifier.py`、`src/brain/router.py`、`src/listener/wecom_uia.py`、`config/store_catalog.yaml`、`tests/test_live_shadow_regressions.py`、`DEV_NOTES.md`、`AGENTS.md`。
- **新增规则 / 注意事项**：
  - 修复 8 类高频易错消息：`补29.8上机使用优惠卷扣网费了`（防误发券）、`补两个小时网费59.6`（带具体元数走补网费而非发 2 小时券）、`再给补一张7折餐食券`（防动词混入券名）、`补30停车费2次`（多次总额歧义转人工）、`还能退吗 / 这个退一下`（0ms 退款拦截）、无「把」字 `包夜卷清除一下`（核销券）、`17号ID28755304`（座号+裸 ID 转人工）、`@...@openim` 与 `谢了/好呢/对的/有啊` 0ms 静默忽略；
  - 新增 OCR 纠偏：`银否Plus → 银杏Plus`、`双子电竞 → 双子星电竞`、`蓝签 → 蓝淼`、`蜜桌 → 蜜菓`、`博奔 → 博奕`；
  - 门店清单扩充至 **71 个连锁 / 776 家门店**（新增临沂未来、新疆巨人、东莞金吉拉、罗定狂牛、西安天岚、南宁熊猫、微玩、风屿谷、燚家、千年虫、左右、BO、启扬、蜂芒等）；
  - 在 `DEV_NOTES.md` 第 3.8 节沉淀《16 类高频易错消息总表》，并在第 4/5 节补齐「关闭本地模型请顺手停监听」「多人模块分工与高冲突配置文件保护规则」。
- **验证情况**：全量 `74 passed`（`pytest -q`），新增 `test_round8_error_prone_message_hardening` 全覆盖。

### 2026-12-21 | tiaotiaohuang0815-ctrl | 初始基线入库与 760+ 条影子巡检规则固化
- **改动范围**：全量核心框架（`src/`、`config/`、`tests/`、`tools/`、`AGENTS.md`、`README.md`、`DEV_NOTES.md`）。
- **新增规则 / 注意事项**：
  - 固化 7 大银杏动作流（含复合多步编排与 `yinxing_clear_netfee` 清空本金+全部赠送）及 4 条智能选券业务铁律；
  - 实景门店清单已扩充至 **57 个连锁 / 691 家门店**，白名单覆盖 **48 个显式群 / 57 条正则**；
  - 固化 760+ 条实战影子巡检沉淀的高危守卫：`不补网费` 群硬拦截、严格连锁边界防跨连锁跳店、总店空壳剔除、退回/返还积分走增量 `+N` 防覆盖清零、按小时补网费主动追问元数、裸 8 位 ID 守卫、`99代600` 代金券守卫、4 秒按发送人隔离防抖、企微最小化抓屏 `-32000` 坐标保护；
  - 确立 `DEV_NOTES.md` 为团队持续维护的共享注意事项记录文档，并与 `AGENTS.md` 绑定。
- **验证情况**：全量 `pytest` 回归测试全部通过，影子模式与本地 `qwen/qwen2.5-vl-7b` 多轮实测稳定运行。
