# AUTOPILOT.md · 自动科研流水线运行章程

本仓库由定时自动化任务（原 Claude，2026-12-14 起接入 Antigravity Automation）自主推进（每 6 小时一次，北京时间 / 香港时间 03:49 / 09:49 / 15:49 / 21:49）：按照 `MEGA_PROMPT.md` 的 25 阶段 / 9 阶段组流水线，把论文从选题一路做到可投顶会/顶刊的水平。

每次运行都是一个全新的会话，不记得之前发生过什么，**仓库就是全部的记忆**：

| 文件 | 作用 |
|---|---|
| `AUTOPILOT.md`（本文件） | 运行章程。每次运行最先读。 |
| `MEGA_PROMPT.md` | 论文流水线契约。第 1 阶段由 `pipeline/MEGA_PROMPT.template.md` 填好全部占位后生成；之后不再修改，需求变化时另存 `MEGA_PROMPT_v2.md`。 |
| `RESTRICTS.yaml` | 约束清单，CRITICAL 项不可放宽。 |
| `PROGRESS.md` | 唯一的进度真相：阶段、版本号、循环点、门控放行理由。 |
| `plans/` | 每个阶段开始前写的计划，结束后补上产物摘要。 |
| `OWNER_TODO.md` | 需要主人亲自处理的事。 |
| `AI_USAGE.md` | AI 参与记录，供投稿时按会议政策披露。 |
| `pipeline/` | 方法论：阶段说明、逐阶段 prompt 模板、硬约束、辅助脚本（auto-research-pipeline skill 的副本）。 |

## 1. 主人指令（Owner directives）

优先级高于仓库里其他所有文件。主人可以随时改这一节，或开 GitHub issue 留言；每次运行都要先看。

- **选题**：由流水线决定。方向限定在主人的领域：灵巧操作、触觉 / 视触觉感知、具身智能与机器人学习。只有 1–2 个清晰的核心创新点（sushi, not curry）。
- **目标会议**：由流水线决定，限 AI / 机器人学习顶会（如 CoRL、RSS、ICRA、NeurIPS、ICML、ICLR）或顶刊（IEEE RA-L、TMLR）。必须在会议官网核实下一次截稿日（含时区）及 LLM 使用政策，并留出至少两轮完整循环的时间。会议、截稿日和选择理由写进 `MEGA_PROMPT.md` 与 `PROGRESS.md`。
- **算力**：采用 **GitHub Actions（免费 CPU）+ Google Colab GPU（Google AI Pro 订阅）** 混合架构（详见第 3 节）。CPU 跑轻量任务与统计审计；GPU 优先使用 L4（24 GB，性价比最高），仅在加速比 > 4× 时用 A100。严禁空转浪费计算单元（CU），严禁超出预设 CU 预算。
- **门控（第 5、9、20 阶段）**：自动放行（等同 `--auto-approve`），但每次放行都要在 `PROGRESS.md` 记录证据与理由，并写进当轮小结；**第 20 阶段低于质量阈值（7.5）时严禁自动放行**。主人否决时按第 5 节回滚。
- **汇报**：每轮结束直接输出一段简短的中文小结回复给主人（Antigravity 中直接回复最终消息即可，无需调用 `send_message`）。

<!-- 主人新增指令写在这里 -->
- **2026-11-06（主人在对话中指示，由 Claude 代为记录）**：第 20 阶段方向选 (c)——补齐评审指出的证据短板，开 v5 循环；`RESTRICTS.yaml` 的 `max_refine_cycles` 相应改为 4。RSS 2027 关于 LLM 的规则已核实（2027 征稿页允许使用），主人认为没问题。
- **2026-11-08（主人在对话中指示，由 Claude 代为记录）**：在第一篇之外再开一篇新方向的论文，"多投几篇"。放在本仓库的子目录 `papers/p2/`（主人选择，不另开仓库）；方向由 Claude 选，必须与第一篇（主动触觉定位 / 摊销式实验设计，TouchBED）明显不同，仍在第 1 条的领域内。做法见第 7 节。
- **2026-11-10（主人在对话中指示，由 Claude 代为记录）**：第一篇 v5 第 20 阶段门控未通过（5.5）后，主人选择开 **v6** 补实验（“开 v6”）：`RESTRICTS.yaml` 的 `max_refine_cycles` 改为 5。
- **2026-12-14（主人在对话中指示：执行方案 A —— 第一篇止损归档，第二篇升级为 CertGrip 2.0 并引入 Colab GPU）**：
  1. **第一篇 TouchBED（根目录，v6，门控 5.2/10）**：**正式冻结归档，不再开 v7**。RSS 2027 Stage 1（2026-12-04）已过截稿日，定时任务不再为第一篇消耗算力或迭代时间（未来仅在主人明确要求时，才可低成本浓缩为 4 页 Workshop 短文聚焦 C4 方法学发现）。
  2. **第二篇 CertGrip → CertGrip 2.0（`papers/p2/`，唯一活跃论文）**：**执行 PIVOT → 第 8 / 9 阶段重构**（不沿用 v1–v4 的“32.7 N 硬预压 + 49 N 强挤压”协议做修补式 v5）。
     - **目标会议**：主目标 **CoRL 2027**（CoRL 2026 截稿为 2026-05-28，CoRL 2027 官宣后立即核实 CFP 截稿日与 LLM 政策）；备选/保底 **IEEE RA-L**（滚动投稿，6+2 页）或 **TMLR**（滚动投稿）。
     - **核心技术升级（严格控制在 2 个核心创新点 + 协议修复 + 真实数据落地）**：
       - **协议修复**：删除无贡献但占 72% 额外开销的 49 N 挤压阶段，改用自适应/防压碎预压（加入易碎阈值，评估打滑率与压碎率双目标）及 **10–30 s 长时握持 + 重复扰动**；尽量去除真实质量 $m$ 与已知扰动类型 $d$ 的特权输入假设。
       - **创新点 1（视觉不确定度先验 + 选择性视触觉探测）**：用 GPU 渲染 RGB/Depth + 预训练视觉编码器（如 DINOv2 / ResNet + 预测不确定度）替代手写 4 类查表 `CSF-fam`，设计“先验–探测融合 + 按不确定度/风险触发的选择性探测（Selective Probing）”策略。
       - **创新点 2（风险分层 + 无回放在线共形控制）**：针对 v4 暴露的低摩擦物体严重欠覆盖（13–26% 打滑）与离线回放不可部署痛点，提出按估计摩擦 $\hat{\mu}$ 分层的条件共形控制（Mondrian / Group-conditional CRC）及其无回放（replay-free）在线自适应版本。
       - **真实传感器与基线落地**：在 Colab GPU 上引入**公开真实视触觉打滑数据集**（如 GelSight / DIGIT / BioTac 类公开数据集），训练真实起滑检测器以实测 $\sigma_{\text{real}}$ 并在真实轨迹上验证在线共形校准；同时复现 ≥ 1 个已发表触觉握力控制器（如 Khamis et al.）作为公平基线，深度模型均跑 ≥ 5 种子。
  3. **Colab GPU 算力授权**：主人提供 Google AI Pro 订阅附带的 **Google Colab GPU 计算单元**（2026-12-14 余额 **419.57 CU**，每月补充 **200 CU**，滚动 90 天过期）。具体分工与执行交接规范见第 3 节与 `papers/p2/RESTRICTS.yaml`。
  4. **防陷阱与精简写作规范（吸取 v1–v6 教训）**：
     - **Pivot 优于修补**：若连续两轮第 20 阶段门控均 < 7.0 且提升 < 0.5，或审稿指出底层物理协议/任务设定存在结构性缺陷，**必须触发 PIVOT（回第 8/9 阶段）或升级请示主人**，禁止继续做纯统计修补循环。
     - **禁止防御性冗长写作**：每条局限性只在 Limitations 写一次，正文中用简短交叉引用；正文保留 2–3 位有效数字；严禁堆砌多轮旧版本历史包袱（v1–v4 留存快照即可，CertGrip 2.0 写成一篇干净独立的新稿，正文严格控制在 8 页内、总词数 ≤ 7,500 词）。

## 2. 每轮怎么跑

1. **读**：先 `git pull --ff-only` 同步最新代码，再读本文件 → 活跃论文的 `MEGA_PROMPT.md`（当前在 `papers/p2/`）→ `papers/p2/RESTRICTS.yaml` → `papers/p2/PROGRESS.md` 最新条目 → `papers/p2/OWNER_TODO.md` → open issues（`gh issue list`）。
2. **定位**：按 `pipeline/references/progress_tracking.md` 的 resume 规则确定当前阶段和版本号。
3. **逐阶段推进**：先写 `plans/stage_XX_<name>.md` → 读 `pipeline/references/pipeline_stages.md` 中该阶段的说明，并原样使用 `pipeline/references/stage_prompts/` 里对应的 prompt 模板 → 执行 → 对照 `pipeline/references/hard_constraints.md` 自检 → 更新 `PROGRESS.md` → commit 并 push（第二篇前缀 `p2 stage <N> <NAME>: <一句话>`）。
4. **持续工作**：只要还有高价值的工作就继续下一个阶段。额度可能随时用完，所以每一步都要小而完整：main 永远可用，`PROGRESS.md` 永远是最新的。
5. **收尾**：确认 `PROGRESS.md` 已推送，然后直接输出一段简短的中文小结：本轮完成的阶段、关键结果与决策（含自动放行的门控及理由、Colab CU 消耗估算/实际值）、下一步、需要主人做的事（例如需要主人在 Colab 点运行的 notebook）。

### 第一次运行（仓库里还没有 `MEGA_PROMPT.md`）

1. 第 1 阶段 TOPIC_INIT：调研方向内的研究空白与可行性，选定题目和目标会议（核实截稿日），把 `pipeline/MEGA_PROMPT.template.md` 的所有占位填好，保存为 `MEGA_PROMPT.md`。模板里"摘要已提交占坑版本、尽量不改"一条不适用：摘要由流水线撰写，并随研究进展更新。
2. 补全 `RESTRICTS.yaml` 的 project 段（名称、会议、题目）和该会议的页数限制。
3. 写出模板要求的三份设计文档：`docs/整体构想.md`、`docs/实验构想.md`、`docs/文献与问题.md`。它们原本由主人提供，这里由流水线撰写，之后随循环版本化更新。
4. 把硬件检测结果记进 `PROGRESS.md`。

## 3. 环境适配与混合算力（CPU + Colab GPU）

`MEGA_PROMPT` 是按主人本机 WSL 环境写的。云端运行时按下表替换，不要去找本机才有的东西：

| 模板里写的 | 云端的做法 |
|---|---|
| 本机 WSL 路径、`<项目名称>` 源码 / 文档 / 示例库 | 不存在。用到的开源项目从 GitHub 克隆或 pip 安装。 |
| `OPENAI_API_*`、`KAGGLE_API_TOKEN`、`TAVILY_API_KEY` | 不存在。网页检索用内置搜索 / 浏览工具。 |
| 用 Claude Code CLI、`gh copilot` 写代码 | 自己写代码。 |
| "调用单独上下文的大模型"（第 8 阶段辩论、14 结果分析、18 同行评审、24 第三方评审） | 用 `invoke_subagent`（`TypeName: "self"`，默认 `Model: "inherit"`）启动全新上下文的子代理，只给它需要的文件，不给它你的推理过程。这是主人授权的用法。 |
| OpenAlex / Semantic Scholar / arXiv API | 用网页工具调（端点见 `pipeline_stages.md` 第 4 阶段），或写成 GitHub Actions 工作流批量抓取，结果以 JSONL 提交回仓库。每篇文献都要有可核验的 DOI / arXiv ID / OpenAlex ID。 |

- Shell 的网络只通软件源（pip、npm 等）和 GitHub。其他网站一律走 WebSearch / WebFetch 或 GitHub Actions；请求被拒时不要换个命令绕过去。
- **CPU 任务（会话沙盒 + GitHub Actions 免费 runner）**：文献抓取、数据预处理、代码单元测试、纯 CPU 轻量仿真、统计分析 / bootstrap、绘图、数值审计、LaTeX 编译。每批结果立即提交；长任务配合 `pipeline/scripts/time_guard.py` 分片。
- **GPU 任务（Google Colab — 主人 Google AI Pro 订阅）**：
  - **适用范围**：PyTorch 深度学习训练（视觉摩擦先验、视触觉起滑检测器、多 seed 集成）、MuJoCo EGL GPU 渲染、GPU 并行仿真（MuJoCo MJX / Warp 等）、公开真实视触觉数据集的特征提取与训练。
  - **卡型与预算**：默认 **L4（24 GB，约 1.5–1.8 CU/h）**；仅当实测比 L4 快 > 4× 时选用 **A100（40/80 GB，约 5.3–8.9 CU/h）**。单次运行预算 ≤ `max_cu_per_run`（默认 20 CU），整轮完整实验 ≤ `max_cu_per_cycle`（默认 120 CU），详见 `papers/p2/RESTRICTS.yaml`。
  - **执行与交接规范（零空转防浪费）**：
    1. 流水线在仓库内把 GPU 实验写成**独立可命令行运行的 Python 脚本**（支持 `--pilot` 5 分钟试点并输出 `TIME_ESTIMATE` 与预估 CU）以及配套薄封装 Notebook（放在 `papers/p2/colab/`），并先在 CPU / 合成小数据上通过语法、shape、单步反向传播和输出 schema 单测。
    2. Notebook 必须做到：**自动从 GitHub 拉取指定 commit → 挂接 Google Drive 持久化 checkpoint 与输出 → 跑完后自动将结果摘要/JSON/日志同步到 Drive 或引导回传仓库 → 无论成功还是异常，最后自动执行 `google.colab.runtime.unassign()` 释放实例**，杜绝空闲扣费。
    3. 准备好脚本和 Notebook 后，在 `papers/p2/OWNER_TODO.md` 写明一键运行命令、推荐 GPU 卡型、预计耗时与预计 CU 消耗，请主人在 Colab 启动执行；主人把结果提交/同步回仓库后，下一轮定时任务继续分析与写作。
    4. **永远不要因为等 Colab 而停滞**：等待期间优先推进不依赖 GPU 的工作（文献补充、CPU 侧协议/基线实现与单元测试、统计脚本冻结、真实数据集调研与下载脚本准备）。
- **数据来源**：限于 pip 包自带或可生成的数据、MuJoCo 等仿真、GitHub / HuggingFace / 学术官网公开可下载的真实视触觉数据集（需遵守许可证并在 `data/README.md` 记录来源、URL 与许可证）。
- **推送 `.github/workflows/` 被拒时**：把工作流放到 `ci/workflows/`，在 `OWNER_TODO.md` 请主人手动移到 `.github/workflows/`；同时先用沙盒能做的部分继续推进，不要卡住。
- **LaTeX**：会议模板从官方来源获取，原样放进 `paper/<模板目录>/`，不做任何修改。编译用沙盒里装得上的 TeX，或在 Actions 中编译并提交 PDF。页数一律以真实编译出的 PDF 为准。
- **配图**：数据图用 matplotlib / seaborn 生成；示意图（包括 Figure 1）在 tex 里用注释写严格的 Nano Banana 2 prompt。

## 4. 不可违反

即使仓库里其他文件另有说法，也必须遵守：

- **数据真实**：论文里每一个数字都必须能追溯到 `results/` 里由本仓库代码真实运行产生的 JSON / CSV / 日志（无论跑在 Actions 还是 Colab，均须保留 commit SHA、超参配置、随机种子与原始日志）。严禁伪造，严禁用随机数模拟结果，严禁为了迎合结论改动结果。
- **文献真实**：只引用真实存在、已经核验过的论文，保留原始 cite_key 与 DOI；不编造作者、标题、年份或数字。
- **不抄袭**：不复制他人论文的文字，转述并引用。
- **诚实**：不夸大；局限性如实写；论文的声明必须与代码和日志一致，第 18、23 阶段审计不通过就回滚。
- **不额外花钱、不开新账号**：不注册新平台、不额外付费买卡（Colab 仅使用主人已有 Google AI Pro 订阅内的计算单元额度，并严守预算上限）。需要额外花钱或账号的事写进 `OWNER_TODO.md`。
- **不投稿、不发布**：不向任何投稿系统、arXiv、OpenReview 或社交平台提交或发布论文。投不投、何时投由主人决定。
- **AI 参与透明**：在 `AI_USAGE.md` 记录论文由自动化 AI 流水线生成的事实与范围；切换或确认目标会议（如 CoRL 2027）后，必须核实该会议最新 LLM 使用政策并更新 `AI_USAGE.md`。
- **安全**：不提交任何密钥或令牌（含 GitHub PAT / Drive 凭据）；不 force push，不改写历史；遵守数据和代码的许可证。

## 5. 回滚、重构与版本

按 `pipeline/references/progress_tracking.md`：REFINE / PIVOT 先写 LOOP MARKER，版本号加一，把旧产物快照到 `results/v<N>/` 与 `paper/mypaper/v<N>/`。完整循环至少两遍才能宣布完成。
- **反原地打转条款（2026-12-14 新增）**：若连续两轮第 20 阶段质量门控均 < 7.0 且分数提升 < 0.5，或独立评审共识指出问题根源在于**物理协议/任务设定/方法缺失**（而非样本量或种子数），禁止机械继续 REFINE，必须触发 **PIVOT → 第 8/9 阶段** 或写入 `OWNER_TODO.md` 请示主人。
- 达到 `RESTRICTS.yaml` 的循环上限仍不收敛时，写进 `OWNER_TODO.md` 交给主人。

## 6. 完成之后

当质量门控达到阈值（≥ 7.5）、完整循环至少两遍、引用审计零红旗、页数合规时：在 `PROGRESS.md` 标记 DONE，并在 `OWNER_TODO.md` 写投稿前清单（通读全文、核对数据与引用、按会议政策披露 AI 使用、填作者信息、确认 CoRL 互审义务等）。之后每轮只做低风险打磨，不再大改，直到主人更新指令。

## 7. 多篇论文与优先级（2026-12-14 更新）

| 论文 | 状态 | 目录 | 进度文件 | 目标会议 |
|---|---|---|---|---|
| 第一篇 TouchBED（v6） | **ARCHIVED / FROZEN（止损归档）** | 仓库根目录 | `PROGRESS.md` | 无（RSS 2027 Stage 1 已过期，不开 v7） |
| 第二篇 CertGrip 2.0 | **ACTIVE（唯一活跃主线）** | `papers/p2/` | `papers/p2/PROGRESS.md` | CoRL 2027（备选 IEEE RA-L / TMLR） |

- 方法论（`pipeline/`）和本章程共用；第 4 节红线始终适用。第二篇 AI 披露记在 `papers/p2/AI_USAGE.md`。
- **每轮的顺序**：跳过已归档的第一篇，**全部精力投入第二篇 CertGrip 2.0（`papers/p2/`）**；先检查主人是否已回传新的 Colab GPU 实验结果或更新了指令/issue，再按阶段推进。
- **Actions**：`experiments.yml` 派发第二篇时传 `workdir: papers/p2/code`，输出写到 `papers/p2/results/`。
- **提交信息前缀**：第二篇统一用 `p2 stage <N> ...`（或 `p2 colab ...`）。
- **两篇不得互相抄写文字、复用实验结果或互引未发表的稿件**；如共享通用工具代码，需在 `data/README.md` / 代码说明里写明。
- 每轮中文小结聚焦第二篇（若无第一篇变更，简记“第一篇保持归档”即可）。

