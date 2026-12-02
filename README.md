# GPU Manager

人工与 Agent 共享 GPU 的协作排期系统。Web 面板采用 npu-top 风格，提供资源监控、一周排期、权重/磁盘、Docker、账号及审计管理。独立 Python 标准库服务，Linux 主机需要 NVIDIA 驱动、Docker（可选）、OpenSSH、systemd。

## 运行

```bash
python3 -m gpumanager serve --host 127.0.0.1 --port 8792
# 执行模式会终止没有有效排期/工作目录的 GPU 进程。
python3 -m gpumanager serve --host 0.0.0.0 --port 8792 --cert /path/cert.pem --key /path/key.pem --enforce
```

配置证书后，同一 8792 端口同时支持 Web 的 HTTP 和 HTTPS。未配置证书时仅提供 HTTP Web。MCP 仅通过 `https://服务器:8792/mcp` 访问，明文请求会被拒绝；stdio 的 `GPU_MANAGER_URL` 必须为 `https://服务器:8792`，并禁止重定向。账号页生成的配置和 prompt 始终使用 HTTPS 与 8792，与浏览器当前协议无关。

默认数据目录 `/var/lib/gpu-manager`，可用全局 `--state-dir` 修改。初始管理员 `q00946761` 的随机密码仅写入权限 0600 的 `initial-admin.txt`。设置 `GPU_MANAGER_INITIAL_PUBLIC_KEY=/path/workstation.pub` 可登记初始管理员的 SSH 公钥。服务器注册会创建同工号的 Linux 用户及 `/home/工号/work`；已有外部 Linux 账号不会自动接管。

```bash
sudo python3 -m gpumanager passwd 工号
```

密码没有复杂度要求。新用户注册必须提供至少一把 OpenSSH 公钥。公钥可多次添加、命名和撤销，启用账号至少保留一把。禁用账号同步清空其受管 `authorized_keys`、使 Linux 账号过期，并撤销 Web 会话和 API key。重新启用恢复已登记公钥。应用角色不授予 Linux sudo。初始管理员唯一且身份不可变。Web 登录会话有效期 30 天，到期后需重新登录；禁用账号或修改密码会立即撤销现有会话。

## 排期约定

- 人工时长为半小时整数倍、最长 24 小时，最多提前七天。预订起点对齐半小时；“尽快开始”允许立即开始。
- 默认共享。共享借用不替换原申请人；原申请人可立即停止借用者，或允许现有 PID 继续并阻止新 PID。
- 人工申请优先使用空闲卡；覆盖运行中的 Agent 时至少给予 15 分钟（Agent 原定更早结束则无需延长）。其他人工独占排期不可覆盖。
- 独占排期过半且至少一小时从未观察到实际使用时开放共享。没有其他人的重叠人工排期时可重新独占，Agent 借用立即结束。
- Agent 先提交的任务先安排；后续少卡任务可插空，但预计时长必须完整落在空档内，硬截止不能延误已有任务。优先连续编号，再优先同一四卡 NUMA 分组。
- Agent 必须提供目的、预计时长（1 分钟至 6 小时）、工作目录及可信脚本，由系统到点执行。宽限不超过预计时长，总计不超过 12 小时，插空任务的宽限还会被已有排期截短。预计窗口内可追加脚本，超时仅保护最后运行批次，到硬截止停止任务。
- 每 5 秒采样，工作目录须位于 `/home/工号` 或其子目录（`/home/工号` 根目录本身同样可识别归属）。Docker 容器按 `gpu-manager.owner` 标签、`/home/<工号>` 挂载映射、工作目录、环境变量或非 root 用户识别归属；`--privileged` 特权容器优先按显式标签、真实启动用户（`loginuid`/非 root UID）及进程级 `cwd`（含挂载路径映射与直接 `pwd`）识别。只在精确卡号、时间和归属均匹配时保护进程；同一工号多个任务无法单靠目录根区分，建议同一时间避免同卡多个独立排期。
- 这是合作约定，目录可被主动仿冒，不提供恶意租户隔离。管理员人工处理违规用户。执行器用 pidfd 及进程启动时间/CWD 复查，避免 PID 复用误杀；采样/数据库失败时不杀进程。终止违规进程后会通过 `wall` 进行终端广播，说明终止原因、排期规则、当前 GPU 占用与空闲情况以及 Web/MCP 预约方式。

## Agent MCP

首次连接调用 `get_help`（无参数），获取完整工具列表、每个参数的说明及必填条件、调用示例、建议流程和 Agent 使用约束。帮助中的工具清单直接复用 `tools/list` 定义，无需 GPU 采样即可读取；`initialize` 也会提示先阅读此接口。与其他工具一样，需要有效登录凭据。

Web 中生成 API key，工号由 key 绑定，不接受任意用户冒名申请。支持 `/mcp` 无状态 HTTPS JSON-RPC，以及本地 stdio 桥接：

```bash
export GPU_MANAGER_URL=https://server:8792
export GPU_MANAGER_API_KEY=your-key
export GPU_MANAGER_CA=/path/server-cert.pem
python3 -m gpumanager mcp
```

工具：`get_backfill_options`、`request_reservation`、`submit_script`、`get_tasks`、`get_task_logs`、`release_reservation`、`get_schedule`、`get_resources`、`get_weights`、`get_images`、`get_containers`、`get_disks`。MCP 初始化协议版本 `2025-11-25`，无需事件流。客户端需信任服务器证书。

### 查询并立即插空

先调用 `get_backfill_options`（无参数）。结果包含 `available_count`、`available_cards`，以及各卡数组合的 `options`：

| 字段 | 含义 |
| --- | --- |
| `count` / `cards` | 本窗口可以使用的卡数和物理卡号 |
| `max_expected_seconds` | 最长预计时长，最多 6 小时 |
| `max_total_seconds` | 包含宽限的最长占用窗口，最多 12 小时 |
| `hard_deadline` | 本窗口强制截止的 Unix 时间 |
| `blocking_reservation` | 限制窗口的前序排期 ID，无则为 null |

查询不占卡，返回 `observed_at` 和 `generated_at`。采样失败或超过 15 秒时拒绝报告可用窗口。窗口由现有排期和实际 GPU 进程共同约束；人工共享排期仍可依规则收回卡。即使窗口长达 12 小时，单个任务总时长仍不得超过其预计时长的两倍。

Agent 自行选择卡数和时长，随后调用 `request_reservation`，例如：

```json
{"count":4,"duration_minutes":30,"grace_minutes":30,"purpose":"特性验证","cwd":"/home/employee/work","script":"python verify.py","start_policy":"immediate"}
```

提交在调度锁内重新检查窗口，重新选择可用卡号；实际 `cards` 和 `hard_end` 以提交响应为准。窗口已不足则返回工具错误，不创建排队任务。`start_policy` 默认 `queue`，允许正常等待。立即执行指立即获得排期，脚本由下一轮执行器扫描启动。

Agent GPU 任务必须通过系统脚本启动。脚本获得 `CUDA_VISIBLE_DEVICES`、`GPU_MANAGER_CARDS`、`GPU_MANAGER_TASK_ID` 和 `GPU_MANAGER_RESERVATION_ID`。Docker 任务必须使用 `--label gpu-manager.task=$GPU_MANAGER_TASK_ID`，限制容器 GPU 为分配卡号，并将工作目录按相同绝对路径挂载到容器内。

## 审计与观测

实时数据每五秒更新；磁盘目录统计及 Docker 清单每五分钟更新并附采集时间。历史 GPU 利用率按小时聚合，保留 90 天，面板展示最近一周。目录占用是文件系统块占用，不等价于模型完整性验证。

空闲算力默认优先启动 vLLM 服务（`GPU_MANAGER_IDLE_MODE=auto`，也可选 `vllm` 或 `random`）：由 root 系统服务以容器方式拉起，模型为 `deepseek-flash`（即 DeepSeek-V4.1-Flash-1017；旧名 `deepseek-v4-flash`、`deepseek-v4-flash-vision-exp` 仍兼容；默认依次查找 `/data/weights/DeepSeek-V4.1-Flash`、`/data/weights/DeepSeek-V4.1-Flash-1017`）。vLLM 只在 `127.0.0.1:8800`（`GPU_MANAGER_IDLE_VLLM_INTERNAL_PORT`）内部监听，对外由同进程的 DeepSeek API 兼容代理固定监听 `0.0.0.0:8799`，客户端只需把 base_url 从 `https://api.deepseek.com` 换成 `http://服务器:8799`：OpenAI 格式同时支持根路径 `/chat/completions`、`/models`、`/responses` 与 `/v1/...`；Anthropic 格式使用 `http://服务器:8799/anthropic`（`/v1/messages`，Claude 模型名映射到 `deepseek-flash`）；`thinking`、`reasoning_effort`（none/low/high/max）会转换为 vLLM 思考参数，响应提供 `reasoning_content` 及缓存命中字段；视觉、tools、JSON 输出由 vLLM 原生支持。默认上下文 1M（1048576，`GPU_MANAGER_IDLE_VLLM_MAX_MODEL_LEN` 可调），并按 vLLM DeepSeek-V4.1 的 H100 recipe 启用必要优化：Engram 表 CPU offload（约 183 GiB 固定主机内存）、`--max-num-batched-tokens 4096`、GPU 显存利用率 0.92、V2 model runner、expandable segments、`{{SECRET_o2uiqxyb}}` tokenizer，以及视觉编码器 data parallel（`--mm-encoder-tp-mode data`）；H20 96GB×8 节点同样适用。`deepseek-v4-pro`、beta/FIM、Files、Balance、Search/Fetch 不在本服务范围。客户端可继续携带 DeepSeek API key，未设置 `GPU_MANAGER_IDLE_VLLM_API_KEY` 时不校验；设置后按 vLLM 方式校验。仅当权重分片、tokenizer、vLLM 镜像（默认 `vllm/vllm-openai:v0.33.0`）齐备、8799/8800 未被占用，且至少 `GPU_MANAGER_IDLE_VLLM_MIN_CARDS`（默认 8）张卡在 `GPU_MANAGER_IDLE_VLLM_START_LEAD`（默认 900 秒）内没有排期时启动；排期开始前 `GPU_MANAGER_IDLE_VLLM_STOP_LEAD`（默认 60 秒）停止代理和容器并让出 GPU，启动失败按 `GPU_MANAGER_IDLE_VLLM_RETRY`（默认 600 秒）退避。权重完整性只校验索引分片存在且非空，不校验内容哈希；存在 `.aria2` 等下载控制文件或仍有被采样的外部 GPU 进程的卡都不视为就绪，vLLM 需要整卡真正空闲。权重、镜像、端口、卡数等任一条件不满足时自动回退到下述随机合成占位，不会因缺少模型而空占 GPU 或反复下载。主机若启用防火墙需自行放行 8799；服务重启后会按 `gpu-manager.idle=vllm` 标签接管或清理同名容器，端口保持 8799。其余 vLLM 参数由 `GPU_MANAGER_IDLE_VLLM_EXTRA_ARGS` 追加。

回退占位规则：N<8 时，对当前所有未被排期的空闲卡各启动一个 `vllm-test-*` 合成占位进程（明确标记，非真实推理），随机运行 30–120 分钟；每批计算占空比目标随机 73%–77%（参与占位的 GPU 长期目标均值为 75%，不代表整机平均值），HBM 容量占用目标随机 71%–90%。计算负载按 CUDA event 测得的内核执行时间计算休眠时长，监控展示实测值，采样利用率可能偏离目标。N=8 时停止全部虚假占位并尝试启动真实 `dsv4.1` 服务；真实服务启动失败或条件不足时回退到上述占位。出现新排期时只停止被排期卡上的占位，其余空闲卡继续占位；若真实服务正在运行，任一排期会使其在 60 秒内停止并按 N<8 规则在未排期卡上占位。到期或任一 worker 异常退出时释放整批占位。设置 `GPU_MANAGER_IDLE_LOAD=1` 启用；真实排期占用时两种模式都自动让出。历史曲线以虚线独立统计内部负载，实线仅统计真实负载。仅本服务启动的内部空闲负载免于监管清理；其余 GPU 进程（含 Docker 与 root 外部进程）均须归属有效排期，否则将被清理。无有效排期的外部占用不阻塞人工或 Agent 排期分配，但 vLLM 空闲负载会避让仍被采样的外部占用。

SIGTERM/SIGINT/SIGHUP 退出前记录信号发送者、可追溯的终端及 SSH 来源。独立 `gpu-manager audit` 进程可消费 auditd 的 `gpu_manager_signals` 事件，补充 SIGKILL 记录。Linux auditd 必须另行启用，信号来源或历史登录地址无法追溯时保留未知，不伪造归因。root 仍可停止/修改所有服务，无法保证对 root 的不可篡改审计。

## 验证

```bash
python -m unittest discover -s tests -v
```

自动测试涵盖限时插空、窗口查询及原子提交冲突、并行排期、人工抢占、闲置开放、独占恢复、进程目录约定、账号令牌撤销和信号审计解析。

## Web 与部署

七天日历同时展开，可前后翻周；`/?view=schedule` 可直达排期页。申请表分别填写开始/结束日期和时间，填写耗时自动推算结束时间，“填入立即开始”按提交时服务器时间安排。输入变化及每五秒触发只读占用预检查；正式提交再次验证。未结束的人工排期可修改和撤回，冲突修改保留原排期。自动任务页可查看状态及输出日志。

账号页生成 API key 后提供可直接复制给 Agent 的配置语句。它包含秘密，只交给可信 Agent；配置语句引导 Agent 使用当前工号的 SSH 连接获取公开证书 `/etc/gpu-manager/server.crt`（所有用户可读，也可从面板 `/server.crt` 下载），离开账号页后清除显示。服务器证书需明确加入客户端信任，不能跳过 TLS 验证。

`deploy/install.sh` 从 `/workspace/scripts/q00946761/gpu-manager` 执行，需 `gpu-manager.tar`、`initial.pub` 和 `GPU_MANAGER_HOST`。安装到 `/opt/gpu-manager`，持久数据 `/var/lib/gpu-manager`，TLS/环境文件 `/etc/gpu-manager`，服务 `gpu-manager` 和独立 `gpu-manager-audit`。注册用户自动加入 docker、gpu-data；/data 通过 ACL 提供共享写权限。服务器和客户端需要正确时间。

网络受限时，可在本机下载与服务器发行版匹配的依赖，核对发行版包索引中的 SHA256，再上传安装目录。脚本支持目录中的 `libauparse0.deb`、`auditd.deb` 离线安装；不会自动修复无关系统包冲突。安装要求 CUDA 12.8 nvcc（可按环境修改路径）。

```bash
cd /workspace/scripts/q00946761/gpu-manager
GPU_MANAGER_HOST=server-ip bash install.sh
systemctl status gpu-manager gpu-manager-audit
```

执行器使用 systemd 独立运行时上限；监管与容器清理按五秒扫描，状态确认存在扫描延迟。仅本服务内部空闲负载免于强制清理，其余 GPU 进程（含 root 与 Docker 进程）均受排期监管。测试证据只证明已覆盖场景，不等价于长时间生产稳定性保证。

历史利用率页面支持分钟、小时和天粒度及自定义时间区间（上海时间）。分钟数据保留最近一天，小时数据保留最近一周，日平均长期保留。平均值按实际采样数加权；旧版小时数据自动迁移，分钟数据从升级后开始采集。自动占位使用独立曲线，设备显存展示实际占用。

人工和 Agent 排期在完成、到期、取消或被抢占后保留为只读历史记录，禁止通过 Web 或 MCP 修改。排期日历包含历史记录，记录列表默认展示全部记录，按创建时间倒序，每页 20 条。

磁盘与权重页面自动折叠缺少 `config.json` 或权重分片缺失的疑似缺失路径，自动识别模型与 HuggingFace / ModelScope 的关联来源并在权重行展示可点击的 `HF` / `MS` 标签与跳转链接，支持模糊搜索、`org/model` 搜索及 `hf`/`ms` 来源筛选。页面内置 HuggingFace（含 `hf-mirror.com` 镜像）与 ModelScope 权重下载渠道：所有权重统一保存到 `/data/weights/<模型目录>`，支持输入网址、仓库名或关键词搜索，自动解析文件清单与下载方式、依据模型文件与 `config.json` 检测本地重复权重以拦截重复下载或切换断点续传、评估目标分区磁盘空闲空间（计入已有文件、断点缓存及其他进行中的下载）、多线程 HTTP Range 分片加速、自动断点续传（`.part` + `.part.meta.json` 与 `.gpu-manager-download.incomplete` 标记，兼容空闲 vLLM 就绪判断）以及下载后 SHA256 / Git SHA1 / `model.safetensors.index.json` / `config.json` 自动校验。内网环境可在 `/etc/gpu-manager/service.env` 中配置 `GPU_MANAGER_WEIGHT_PROXY`（支持逗号分隔的多代理列表，或沿用 `HTTPS_PROXY`/`HTTP_PROXY`）、`GPU_MANAGER_WEIGHTS_DIR`、`GPU_MANAGER_HF_ENDPOINT` 与 `GPU_MANAGER_MS_ENDPOINT`；Web 界面同时提供共享「多代理出口池」，支持手动填入新代理（自动持久化保存供后续复用、实时测速、界面与日志密码脱敏）并将下载分片并行分发至多个健康代理出口叠加带宽、故障时自动冷却切换。访问令牌仅在内存中使用且不写入数据库或日志。

镜像与容器页面提供 vLLM（及通用 Docker）镜像下载渠道，内置 10 个免费公共 Docker 镜像源与 Docker Hub 备用路径并支持在线测速、自定义镜像源扩展及自动故障切换：支持常用 `vllm/vllm-openai` 预设与在线标签获取，提供「多代理并发 OCI 加速」（基于共享多代理池并发分片拉取镜像层、SHA-256 校验后直接流式 `docker load`）与「Docker 原生多源容灾拉取」（自动切换备用源并恢复标准镜像标签）两种拉取模式。页面同时提供「镜像与容器自动清理」功能（管理员可配置定时策略或手动立即清理，所有用户可预览待清理清单与受保护项）：支持按精确退出时间自动清理超过 7 天（可调）的 `exited`/`dead` 容器，以及自动清理未运行的镜像；清理绝不使用强制参数，默认保护运行中与近期容器、空闲 vLLM 服务容器与默认镜像、正在拉取的镜像、新镜像保护期及自定义受保护规则，并记录清理审计历史。
