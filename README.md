# Diamond Paper Feed

## Overview

Diamond Paper Feed 是一个面向金刚石研究的高召回文献监测项目。它每 6 小时从期刊 RSS、OpenAlex、Crossref 和 arXiv 收集论文，统一元数据、按 DOI 或题名去重，并先发布不依赖 AI 的 `filtered_feed.xml`。每天北京时间 08:00，独立的摘要工作流先通过 Semantic Scholar 和 OpenAIRE 补全缺失摘要，再使用 DeepSeek 对固定数量的待处理论文做相关性复筛、分类、中文摘要和器件论文推荐，最后发布综合 AI RSS、器件方向 RSS 与网页。

采集和 AI 摘要完全解耦。第一次运行会回溯数据库最近 30 天，可能一次抓到很多论文；这些候选会先安全地进入持久队列，而不是全部提交给 API。正式日报每天最多向 AI 提交 100 篇候选，每批最多 10 篇。不设置每日 DeepSeek 请求次数上限，但每个逻辑请求最多尝试 3 次，因此重试不会无限进行。待处理队列只消费发表日期仍在最近 30 天内的候选，不让近期更新元数据的历史旧文占用名额；积压清空后通常每天约新增 5–20 篇宽口径候选（历史估计，并非保证数量）。

所有应用层外部 HTTP 请求统一处理瞬时故障：连接错误、超时、HTTP 408、425、429 和 5xx 会在 1 秒、2 秒间隔后重试，每个逻辑请求最多尝试 3 次；认证失败、余额不足、资源不存在、参数错误等永久 4xx 只请求一次。实际请求次数和 DeepSeek token 仍写入 `ai_usage.json`。

项目生成：

- `filtered_feed.xml`：规则筛选后的高召回 RSS，最多 2000 条，适合立即订阅。
- `ai_summary_feed.xml`：累计保留、去重的中文精选 RSS，不再被最新一轮覆盖。
- `device_focus_feed.xml`：从综合精选中进一步筛出的三个金刚石器件方向 RSS，累计保留并去重。
- `ai_summary.html`：按主题展示的累计中文摘要页面，单独注明本轮概览与累计数量。
- `state.json`：去重论文、来源水位和待处理 AI 队列。
- `ai_usage.json`：每日候选数、成功数、请求数和 token 用量（包括推荐请求），不含提示词或凭据；`token_usage_complete=false` 表示超时请求可能已在服务端计费，应以 DeepSeek 控制台为准。
- `fetch_failures.tsv`：当前一轮来源故障分类。

## Covered diamond categories

- 天然与合成金刚石、CVD、HPHT、成核、生长、刻蚀、抛光、键合和转移。
- 单晶、多晶、纳米晶、超纳米晶、纳米金刚石、薄膜与膜片。
- 掺杂、缺陷、晶界、NV、SiV、GeV、SnV 等色心和量子体系。
- 金刚石半导体、功率电子、光电、光子与量子器件。
- 热学、力学、摩擦学、声学、压电、柔性器件和传感。
- 金刚石电极、电化学、催化、表面功能化和生物医学应用。
- 天然金刚石形成、包裹体、矿物学和高压地学。
- 类金刚石碳（DLC）作为相邻方向，分类为 `adjacent-dlc`。

珠宝、营销、影视、体育以及纯数学/计算机中的 diamond graph、diamond norm 等明显歧义会被规则排除。仅将金刚石压砧作为通用实验工具、而不研究金刚石本身或压砧性能的论文不会进入 AI 精选。

## Source architecture

所有适配器都转换为同一种 `PaperRecord`，后续筛选、去重和发布不依赖具体来源：

1. `config/rss_sources.tsv` 保存经真实 GET 验证的官方 RSS/Atom 地址。
2. OpenAlex、Crossref 和 arXiv 首次回溯 30 天，之后每轮从上次成功采集水位回看 30 天，覆盖延迟入库和月精度发表日期的论文。Crossref 同时使用 `from-index-date` 与 `from-pub-date`，两项都必须满足，避免历史论文仅因元数据近期更新而回流。OpenAlex 查询题名和摘要；有 `OPENALEX_API_KEY` 时使用数据库游标，无密钥时按编号翻页。Crossref 继续使用数据库游标。两者每来源每轮最多解析 2000 条；未读完就保存原始起始日期和续页位置，不推进该来源水位。切换 OpenAlex 分页模式时从原窗口起点重读，由已有去重规则吸收重复。
3. 宽松规则产生高召回候选，DOI 优先去重；无 DOI 时按规范化题名和年份去重。旧摘要不会因重复采集而重新请求 AI，新补充的实质摘要仍按既有机制复核。
4. 候选先写入 `state.json` 的 `pending_ai`，再由独立摘要任务按日限额消费。

所有来源（包括期刊 RSS）在日常入库时统一检查真实发表日期：UTC 当日减 `collection.lookback_days` 为含边界的下限；数据库索引更新时间和 RSS 抓取时间不能代替发表日期。缺日期的 RSS 不冒充新文，后续取得可信日期可恢复。已在线但卷期标为未来年份的论文保持原有处理方式。摘要在补摘要前后清理过期队列，NCD 在筛选和实际发送时复核同一时间窗。此规则不删除正常的累计历史精选。

2026-11-17 修复了 11 月 15 日索引查询改动引入的旧文回流，并把此次新增的 4,916 篇历史记录完整归档到 `archives/2026-11-17-stale-index-imports.json`，移出当前队列和订阅；既有历史精选、实际 token 账本及已发送的 Bark 回执保留。详情见 `docs/maintenance/2026-11-17-stale-index-recovery.md`。

当前清单含 157 个活动 RSS 源。2026-09-07 的无 AI 凭据 fresh smoke 使用当时的 158 个源，其中 154 个 RSS 源成功；Crossref 与 arXiv 完成并写入水位，OpenAlex 在后续页发生瞬时网络故障，已保留 368 条规则筛选后的 OpenAlex 记录、原始起始日期和失败页游标，且未推进 OpenAlex 水位。确定性噪声复核后，最终状态和 RSS 各含 723 篇，失败报告含 2 个空 feed、2 个 HTTP 403 和 1 个网络错误。

2026-10-10 的完整实测中，156 个源全部保留，硬失败为 0，软失败为 2；两个软失败均为 Springer 返回的空 feed，其余 Springer 与 Nature 源均通过真实 GET 和解析验证。

2026-11-15 恢复 Diamond and Related Materials 官方 RSS（`https://rss.sciencedirect.com/publication/science/09259635`）：通过项目抓取器连续两次真实 GET 均返回 HTTP 200，并成功解析出 100 条 RSS 记录。该刊现在同时由期刊 RSS 和数据库发现覆盖。重叠回看、索引时间查询与多来源采集可减少漏采，但不能保证每个出版社或数据库都提供每篇论文。

以下期刊族没有通过有界真实 GET 获得稳定官方 RSS，或官方端点受反爬限制，因此标记为“仅数据库覆盖”。它们仍由 OpenAlex、Crossref 和 arXiv 查询覆盖，不应把猜测 URL 加入 RSS 清单：

| 期刊族 | 仅数据库覆盖原因 |
| --- | --- |
| ACS Applied Energy Materials | 官方 RSS 返回 HTTP 403 |
| ACS Applied Materials & Interfaces | 官方 RSS 返回 HTTP 403 |
| ACS Energy Letters | 官方 RSS 返回 HTTP 403 |
| ACS Nano | 官方 RSS 返回 HTTP 403 |
| American Mineralogist | 未找到稳定的官方 RSS 地址 |
| Applied Physics Letters | 官方 RSS 已停用并返回 HTTP 404 |
| Carbon | 官方 RSS 未通过有界 GET 验证 |
| Carbon Trends | 官方 RSS 未通过有界 GET 验证 |
| Crystal Growth & Design | 官方 RSS 返回 HTTP 403 |
| Earth and Planetary Science Letters | 官方 RSS 未通过有界 GET 验证 |
| Journal of Applied Physics | 官方 RSS 已停用并返回 HTTP 404 |
| Journal of Carbon Research | 官方 RSS 返回 HTTP 404 |
| Journal of Physics D: Applied Physics | 官方 RSS 重定向到机器人验证页 |
| Nano Letters | 官方 RSS 返回 HTTP 403 |
| Physics of the Earth and Planetary Interiors | 官方 RSS 未通过有界 GET 验证 |
| Quantum Science and Technology | 尚无经验证的稳定官方 RSS 恢复路径 |
| Semiconductor Science and Technology | 官方 RSS 重定向到机器人验证页 |
| Surface and Coatings Technology | 官方 RSS 未通过有界 GET 验证 |

## Local setup

要求 Python 3.11 和 Git。在 Windows PowerShell 中执行：

```powershell
git clone https://github.com/Llxyyds666/diamond-paper-feed.git
Set-Location diamond-paper-feed
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
python -m pytest -q
```

本地采集不需要 DeepSeek 凭据：

```powershell
python -m diamond_feed.collect --config paper_feed_config.json --state state.json
```

成功后用 PowerShell 验证输出：

```powershell
[xml](Get-Content -Raw filtered_feed.xml) | Out-Null
Get-Content -Raw state.json | ConvertFrom-Json | Out-Null
Import-Csv -Delimiter "`t" fetch_failures.tsv | Format-Table
```

AI 摘要建议通过 GitHub Actions Secret 运行。若确实需要本地运行，应由操作系统或本地秘密管理器注入 `DEEPSEEK_API_KEY`；可选的摘要补全凭据名为 `SEMANTIC_SCHOLAR_API_KEY`。Bark 只由发布后的 GitHub Actions 步骤读取 `BARK_TOKEN`，本地摘要命令不会直接发送通知。然后执行：

```powershell
python -m diamond_feed.summarize --config paper_feed_config.json --state state.json
```

不要把凭据写入 `.env`、PowerShell 脚本、JSON、日志或 Git 提交。

## Configuration

公开配置位于 `paper_feed_config.json`，查询词和排除词位于 `config/queries.json`，RSS 清单位于 `config/rss_sources.tsv`。`config/device_focus_overrides.json` 只保存经过人工确认的精确论文身份及器件方向标签，不会扩大普通关键词匹配范围。默认值也是运行时强制的安全边界：

- `collection.lookback_days`：数据库首次回溯 30 天，后续每轮从上次成功采集水位重叠回看 30 天；续页始终保留原始起始日期。所有来源新入库、AI 待处理和 NCD 通知同时检查以当前 UTC 日期为基准的发表日期下限。
- `collection.raw_feed_max_items`：原始 RSS 最多 2000 条。
- OpenAlex 单页最多 100 条、Crossref 单页最多 1000 条；每来源每轮合计最多 2000 条。若匿名 OpenAlex 窗口超过 10,000 条，会明确报告分页上限并保留进度，不会记成抓完。
- `collection.http_timeout_seconds` / `http_attempts`：网络超时和有界重试。
- `ai.base_url`：`https://api.deepseek.com`。
- `ai.model`：`deepseek-v4-flash-vision-exp`。
- `publication.base_url`：`https://llxyyds666.github.io/diamond-paper-feed`。

修改配置后先运行 `python -m pytest -q`。代码会拒绝非正数、非 HTTPS AI 地址、未知模型、未知配置项，以及高于公开安全上限的候选数或 token 限制。

## DeepSeek Secret setup

1. 在 GitHub 创建空的公开仓库 `Llxyyds666/diamond-paper-feed`，不要自动生成 README、License 或 `.gitignore`。
2. 推送代码后打开仓库的 **Settings → Secrets and variables → Actions**。
3. 分别选择 **New repository secret**，配置 `DEEPSEEK_API_KEY`、`SEMANTIC_SCHOLAR_API_KEY`、`BARK_TOKEN`；采集可另加 `OPENALEX_API_KEY`。
4. `SEMANTIC_SCHOLAR_API_KEY` 用于补全缺失摘要；`BARK_TOKEN` 用于摘要成果成功发布后的两条 Bark 通知。
5. 不要把 Secret 放进 Repository variables，也绝不要把它们的值粘贴到 tracked 文件、issue、日志、提交或聊天中。

采集步骤只接收可选的 `OPENALEX_API_KEY`，通过认证头发送给 OpenAlex，不写进 URL、状态或失败报告。日报和 NCD 的 AI、摘要补全和通知步骤分别读取所需 Secret；采集步骤不接收这些凭据。

## Manual workflow runs

在仓库页面打开 **Actions**：

1. 选择 **Collect diamond literature**，点击 **Run workflow**，分支选 `main`。它会测试、采集并仅提交 `filtered_feed.xml`、`state.json` 和 `fetch_failures.tsv`。
2. 等采集完成后选择 **Summarize diamond literature**，点击 **Run workflow**，分支选 `main`。它会按每日 100 篇候选上限处理队列，并仅提交 `ai_summary_feed.xml`、`ai_summary.html`、`device_focus_feed.xml`、`ai_usage.json` 和 `state.json`。
3. 选择 **Track all NCD papers through Bark** 可独立筛选 NCD/UNCD，并更新 `ncd_feed.xml`；该步照常处理 Bark 待发队列，不需要借此重新发送历史成功通知。
4. 在日志和 `ai_usage.json` 中确认 `candidates <= 100`，检查实际 `requests` 和 token 用量，并确认工作流没有输出凭据。`requests` 是实际尝试次数，不再作为停止任务的每日配额。

定时计划为：采集每 6 小时一次；摘要每天 UTC 00:00，即 Asia/Shanghai 08:00。两个工作流共用同一并发组并在推送前 rebase，避免同一分支重叠写状态。

## Abstract enrichment and recommendation

每日摘要开始时，Semantic Scholar 对最多 500 条尚缺摘要且有 DOI 的记录执行一次 batch lookup；它先处理当日候选，再利用剩余容量补查库中未解决的 DOI。随后 OpenAIRE 只检查当前每日候选中仍缺摘要的记录，每批最多 5 条。单个元数据来源失败只记录安全的来源名、错误类别和状态，不阻断后续摘要。

补全成功的原始摘要会完整保存到 `state.json`，不会按筛选输入的 1200 字符上限截断。即使论文此前只有题名并已作出 AI 判定，后来补到摘要也会重新加入 `pending_ai`，以便基于新证据复筛。Semantic Scholar 和 OpenAIRE 都是元数据流量，不调用 DeepSeek，因此不产生 DeepSeek token 成本。

正式筛选每天最多处理 100 篇，每批最多 10 篇；筛选结束后每日概览使用一个逻辑请求，存在器件方向候选并启用 Bark 时，论文推荐再使用一个逻辑请求，而且推荐先于概览执行。DeepSeek 没有每日请求次数总闸门；单个筛选、推荐或概览请求遇到瞬时故障或无效 JSON 时最多尝试三次。推荐请求对每个候选始终同时保留已存的 `summary_zh`，并包含完整原始摘要，不截断；如果原始摘要仍缺失，则明确标记缺失，并以中文摘要作为选择依据的回退信息。

## Bark alerts

Bark 通过官方 JSON 端点 `https://api.day.app/push` 发送固定两条消息：

1. “金刚石文献日报”列出今日候选、完成筛选、综合入选和器件方向篇数；点击打开 `ai_summary.html`。
2. “今日论文推荐”给出论文标题、方向和推荐理由；点击打开原论文。若当日没有器件方向入选，正文为 `今日无器件方向推荐`；若器件方向 RSS 已发布但推荐请求失败，正文为 `今日推荐生成失败，器件方向 RSS 已正常更新`。

通知步骤只在正常摘要成功且 GitHub 推送成功后运行；推送没有发生时不会发送。两条消息分别独立重试：每条遇到超时、连接错误、HTTP 408/425/429/5xx 或损坏的成功响应时，最多尝试三次；第一条最终失败也不阻止第二条。Bark 失败不会回滚已发布的 feed，也不会让发布工作流失败。同日候选额度已用尽或没有候选的 no-op、独立评估、离线 promotion、单次逻辑 smoke-test 和 collection 都不发送通知。

两条 Bark 消息共用仓库自托管的金刚石器件图标 `assets/diamond-bark-icon.png`，公开地址为 <https://llxyyds666.github.io/diamond-paper-feed/assets/diamond-bark-icon.png>。自定义通知图标需要 iOS 15 或更高版本；图标 URL 作为 JSON `icon` 字段发送，不会拼接到包含设备密钥的请求地址。

## GitHub Pages and Zotero URLs

在仓库 **Settings → Pages** 中将 Source 设为 **Deploy from a branch**，选择 `main` 和 `/(root)`，保存并等待部署。公开地址为：

- 高召回 RSS：<https://llxyyds666.github.io/diamond-paper-feed/filtered_feed.xml>
- AI 精选 RSS：<https://llxyyds666.github.io/diamond-paper-feed/ai_summary_feed.xml>
- 三个器件方向精选 RSS：<https://llxyyds666.github.io/diamond-paper-feed/device_focus_feed.xml>
- NCD/UNCD 专项 RSS：<https://llxyyds666.github.io/diamond-paper-feed/ncd_feed.xml>
- 中文摘要页：<https://llxyyds666.github.io/diamond-paper-feed/ai_summary.html>

在 Zotero 中选择 **File → New Library → New Feed → From URL**（中文界面为“文件 → 新建文献库 → 新建订阅 → 从 URL”），粘贴上面的任一 RSS 地址并保存。刚入门且主要跟踪导师指定方向时，建议优先订阅三个器件方向精选 RSS；需要观察整个金刚石领域时再订阅综合 AI RSS 或高召回 RSS。若 Pages 刚启用返回 404，等待本次 Pages 部署完成后刷新。

若线上 XML 已经增加而 Zotero 数量长时间不变，先重启 Zotero，再右键订阅选择刷新。本次排查中，线上器件 RSS 已从 18 篇更新到 23 篇，但 Zotero 的本地刷新时间仍停在前一天；重启 Zotero 后原订阅立即恢复到 23 篇，因此无需删除订阅，也无需修改 RSS URL 或 GUID。

## Cumulative publication and offline promotion

正式 AI 订阅从 2026-09-08 的新版评测 34175877785 中 15 篇唯一论文开始累计。按用户要求，旧版正式订阅的 10 篇暂不并入：`config/ai_publication.json` 的 `withheld_identity_aliases` 保存其稳定身份标识。暂缓只影响发布，旧论文、摘要和既有判定仍在 `state.json` 与 Git 历史中；以后用户确认后可解除对应暂缓。

每轮发布从状态中重建全部已接受、未暂缓的论文，按 DOI/arXiv/Figshare 身份去重。历史记录不重复发送给 AI，本轮概览只总结本轮通过的论文；即使当天没有新入选，也不清空历史。AI RSS 和 HTML 保留全部累计入选，原始高召回 RSS 仍最多 2000 条。新的否定判定会同步到同一篇论文的所有别名，避免旧副本继续被发布。

`device_focus_feed.xml` 不会取代或缩小上述综合精选。它只保留三类与课题更直接相关的论文：金刚石功率器件、射频器件与探测/传感器（包括已经实现为器件的 NV/SiV 传感）；金刚石器件散热、热扩散与异质集成；以及明确关联电子级材料、器件制备、集成或性能的单晶金刚石。纯色心物理、尚未实现的理论传感方案、通用单晶表征和没有器件散热场景的本征热学不进入该订阅。首批从现有 15 篇综合精选中保守确定 4 篇，此后有多少符合就累计多少，不设每周凑数目标。

三个方向标签由每天同一次 DeepSeek 筛选响应给出，不再发起第二轮模型请求；因此候选上限和请求次数完全不变。提示词及返回值多了少量标签文本，token 消耗可能有可忽略的小幅变化。历史首批 4 篇通过精确 DOI 覆盖加入，不重新请求 AI。

已有完整评测可以不花额外模型费用直接转为正式发布：

```powershell
python -m diamond_feed.promote --report evaluations/34175877785/report.json --state state.json --config paper_feed_config.json --output-dir .
```

此命令不需要 API Key，不请求模型；它先校验报告完成状态、记录身份、标题/摘要输入及重复别名的一致性，再同步既有判定并移除已处理队列项。综合 RSS、HTML、器件方向 RSS 和状态作为同一组原子发布，反复导入不产生重复。`ai_usage.json` 不会改写：评测已产生的请求和费用仍保存在原评测目录，不能记成离线同步的新消费。原始评测结果保持不变。

## NCD/UNCD Bark 追踪和专项 RSS

从 2026-11-06 起，新增独立的 `Track all NCD papers through Bark` 工作流，每六小时检查完整采集库中的近期论文（默认真实发表日期最近 30 天；不因近期重索引而补推多年旧文）。DeepSeek 对 NCD/UNCD 候选逐篇判断，覆盖生长、成核、加工、热学、掺杂、器件、电化学及其他应用；符合条件的研究论文、综述、会议论文、学位论文和预印本全部推送，不做每日最佳排名，不受综合日报每天 100 篇候选或三个器件方向限制。只有纳米金刚石分散颗粒、数据附件、封面目录及无关缩写等不会作为 NCD 论文推送。覆盖范围以现有采集来源可获取的题名、摘要为准。

该流程向 DeepSeek 提供完整原始摘要，缺失时先尝试已有的 Semantic Scholar/OpenAIRE 补全；仍缺摘要而题名明确属于 NCD 时，通知标明“仅据标题，缺少摘要”。中文与 NCD/UNCD 缩写也参与采集预筛。另有独立 `ncd_feed.xml`，仅列出 NCD 审核通过的论文，不包含单纯推送测试。

每篇一条 Bark，包含标题、期刊、题录日期、中文摘要、NCD 入选依据和 DOI；点击通知进入 DOI 或论文网页。每轮最多尝试投递 10 条，其余保留待发；这个限制不减少筛选篇数，也不增加每日 API 请求总上限。没有新增 NCD 时不额外发送空通知。

入选看实际研究的材料。一个示例：制备并表征 UNCD 神经电极的论文可以推；罗列多种电极材料、仅顺带提及 UNCD 的综述不推。薄膜厚度、种晶尺寸、期刊名和孤立的 `nanodiamond` 字样不能单独证明最终样品是 NCD。题名明确的 NCD 生长、热学和力学研究不用硬套三个器件方向。旧规则留下的待发条目须按当前题录重新获批；已发回执不重放。

`ncd_watch.json` 保存部署时的历史基线、DeepSeek 判断、独立费用统计、待发消息和 Bark 服务接受回执，不含密钥。既有论文不集中补推；新发现的论文按稳定身份去重。专项 RSS 首次只纳入最近 30 天内且审核仍有效的论文，此后随每轮筛选逐步累计，通过已发布 RSS 保留更早条目；早期 Bark 历史不回填到 RSS。判断失败的候选在下一轮重试，已排除的候选在标题或原始摘要补全后重新判断。NCD 筛选不设每日候选数/请求数上限，每个模型请求沿用瞬时错误重试。

推送前先把待发送队列提交到 GitHub，每篇服务接受后立即保存结果，最后提交所有回执。失败的消息保持待发，下轮只补发未接受项。服务返回接受代表 Bark 接收请求，手机端显示仍取决于设备；网络超时或接受后回执尚未持久化时进程中断可能造成一次重复，因此采用至少一次投递语义。不要删除或重建此文件，否则会丢失去重和补发依据。恢复时从最近已验证提交还原。

手动运行该工作流时，`smoke_paper_key` 可选填一个现有键（例如 `doi:10.1016/j.vacuum.2026.115525`），只测试这一篇并给通知加“测试”标记，不触发历史全量推送。常规运行请留空。测试请求也记入 `ncd_watch.json` 的独立费用；综合日报的 `ai_usage.json` 不包含 NCD 额外请求。

## AI hard limits

- 模型固定为 `deepseek-v4-flash-vision-exp`，Base URL 固定为 `https://api.deepseek.com`。
- 正式日报每天最多选择 100 篇候选提交给 AI，按最旧待处理项优先。
- 同一筛选批次的网络、JSON 和字段错误合计最多尝试 3 次，不是每层各 3 次。格式错误的批次可拆小继续筛；无法判定的单篇留在队列。不同子批次分别计数，`ai_usage.json` 记录实际请求和 token，不把尚未发送的候选算作当日已用。
- 每批最多 10 篇，因此满额运行最多包含 10 个筛选批次；推荐和概览各是一个可选逻辑请求。
- 不设置每日 DeepSeek 请求次数上限。每个逻辑请求只对瞬时错误最多尝试 3 次，永久 4xx 只尝试一次，所有实际尝试都计入 `ai_usage.json`。
- 三个器件方向标签复用上述筛选请求，不增加请求次数；仅可能因输出标签而增加极少量 token。
- 只有筛选请求会把每篇摘要截断到 1200 个 Unicode 字符；推荐请求使用完整原始摘要，不截断，并同时保留已存的中文摘要作为原始摘要缺失时的明确回退。
- 每个筛选请求的输出上限为 4096 token；最终摘要请求的输出上限为 8192 token。
- 采集会先持久化候选。首次 30 天回溯形成的大队列会跨天保留并按每天 100 篇逐步处理，不会突破当天候选上限。
- `ai_usage.json` 只保存日期、候选数、成功数、实际请求尝试数、token 统计及其完整性标记。`token_usage_complete=false` 时，文件中的 token 只是已收到响应的部分，应以 DeepSeek 控制台为准。

## Relevance policy and reproducible evaluation

筛选针对真实金刚石材料及其器件、性能、量子传感和天然地质研究，DLC 单列为邻近方向；排除菱形几何、数学概念、DIAMOND 软件、装饰、品牌/人名，以及仅用金刚石压砧或通用刀具研究其他材料的论文。关键词预筛仍偏召回，`material_context` 不作为硬门槛（几何陶瓷同样可能有这些词），最终使用明确的语义标准。模型 confidence 是自报判断，不等于经校准的正确率。

采集及 AI 待处理队列按 DOI、arXiv DOI/URL/版本标识、Figshare 版本标识合并；不同 DOI 的同名论文不会仅按标题合并。AI 每个唯一候选只判一次，所有原始别名共享结论。矛盾输出会保留队列等待复核，不盲目重试。

手动 `Evaluate full daily digest` 可填写 `baseline=evaluations/34174147048/replay-inputs.json`，重放原始 40 条记录。旧报告未保存作者；该输入快照从原运行的固定 Git 历史恢复作者，并保留原报告不变。新报告已包含作者，后续可直接作 baseline；不完整的旧报告会在模型请求前报错，绝不从当前生产库回填字段。评估使用独立临时状态与费用记录，不消费或修改正式队列；去重后候选数、原始记录数分别统计。隔离评测仍固定最多 40 篇、最多 5 个逻辑模型请求，每个逻辑请求适用相同的三次瞬时故障重试，不会因正式日报上调到 100 篇而扩大评测样本。评估额外费用独立产生。

`evaluations/34174147048/review_labels.json` 是实测前按保存的标题/摘要整理的复核标签；存在证据不足项，不把程序测试通过或单批样本一致率宣传为全库准确率。

## Failure report meanings

`fetch_failures.tsv` 的列为 `timestamp`、`category`、`url`、`detail`。每次采集会重新生成本轮报告，单个来源失败不阻断其他来源。

- 硬失败：稳定 `http_404`、`http_410`、稳定 `parse_error` 和已确认停用的端点。RSS 清单验证时连续确认后才移除，并优先寻找官方替代地址。
- 软失败：`timeout`、临时 `url_error`/`network_error`、HTTP 408/425/429/5xx 等瞬时网络问题，以及 `empty_feed`。这些来源保留在清单中，等待下轮恢复。
- HTTP 403 可能是出版商反爬。没有经真实 GET 验证的官方替代时，期刊改由数据库覆盖。

当全部来源失败时，采集工作流保持失败，不覆盖上一版 `filtered_feed.xml` 或 `state.json`。打开当次 GitHub Actions 运行，在 **Artifacts** 下载 `diamond-collection-failures-…` 即可查看本轮的 `diamond-fetch-failures.tsv`，保留 14 天。

日报会校验完整及部分成功的输出。校验通过后才允许更新 RSS、网页和状态；如果校验失败，仅单独保存校验合格的 `ai_usage.json`，不发 Bark，工作流仍显示失败。运行的 `diamond-usage-…` 附件保留 14 天，便于核对当时的用量。无法判定的候选仍留在队列中。

## Adding sources

只添加出版商官方 RSS/Atom，并使用真实 GET 验证；不要根据 URL 规律猜测。清单必须保留制表符分隔的 `name`、`category`、`url` 三列。

从一个或多个本地文本清单导入、规范化并去重：

```powershell
python scripts/import_rss_sources.py --input C:\path\to\journals.dat --input C:\path\to\期刊.txt --output config\rss_sources.tsv
```

导入会覆盖输出清单，所以先在分支中运行并检查 `git diff -- config/rss_sources.tsv`。随后对完整清单做真实 GET 验证：

```powershell
python scripts/validate_rss_sources.py --sources config/rss_sources.tsv --failures fetch_failures.tsv
python -m pytest tests/test_source_tools.py tests/test_rss_source.py -q
```

验证器会二次确认硬失败、从活动清单中移除稳定硬失败，并保留和记录软失败。若期刊没有稳定官方 RSS，把期刊族加入 `scripts/validate_rss_sources.py` 的 `DATABASE_ONLY_COVERAGE`，在本节同步说明，并依赖 OpenAlex/Crossref/arXiv；不要加入死链。

## State recovery

`state.json` 与输出文件都使用同目录临时文件后原子替换。恢复时不要手工删掉 `pending_ai` 或 `source_continuations`；前者是 AI 故障后继续处理的依据，后者保存 OpenAlex/Crossref 尚未完成范围的原始日期和数据库游标，删除会造成漏抓或重复抓取。

- 工作流失败但 `state.json` 可解析：保留文件并重新运行失败的工作流。队列和上一版摘要会继续使用。
- `state.json` 损坏：先在 GitHub 的提交历史中找到最近一个通过测试的版本，下载或 `git restore --source=<good-commit> -- state.json`，运行 `python -m pytest -q`，再手动运行采集。这样保留已有去重键和队列。
- 必须从空状态重建：先把损坏文件改名保存到仓库外，再删除工作副本中的 `state.json` 并运行采集。系统会重新回溯 30 天，形成新的大队列，仍只按每天 100 篇处理。确认恢复完成前不要提交损坏备份。
- 摘要文件损坏但状态正常：从最近有效提交恢复 `ai_summary_feed.xml`、`device_focus_feed.xml`、`ai_summary.html` 和 `ai_usage.json`，再运行摘要工作流。AI 失败不会主动覆盖最后有效摘要。

恢复后运行：

```powershell
python -m pytest -q
[xml](Get-Content -Raw filtered_feed.xml) | Out-Null
Get-Content -Raw state.json | ConvertFrom-Json | Out-Null
```

## Security

- 允许的凭据名称是 `DEEPSEEK_API_KEY`、`SEMANTIC_SCHOLAR_API_KEY` 和 `BARK_TOKEN`；值只保存在 GitHub Actions Secret 或本地秘密管理器。
- 不跟踪 `.env`、`vendor/`、`__pycache__/`、虚拟环境、用户配置或复制的上游输出 feed。
- 不记录 Authorization 头、完整 AI 请求体、Secret 值或其片段。
- Collection 工作流不接收任何上述 Secret；Summary 与 NCD 工作流按最小范围向筛选步骤注入 DeepSeek 与 Semantic Scholar 凭据，只有发布成功后的 Bark 步骤接收 `BARK_TOKEN`。
- 发布前运行 `python -m pytest -q`、敏感串扫描和 `git diff --check`，并只暂存任务声明的文件。
- 如果凭据曾进入文件或提交，应先在 DeepSeek 控制台撤销并换新，再清理 Git 历史；仅删除当前文件并不能从历史中移除它。
