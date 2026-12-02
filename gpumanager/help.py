"""Agent-facing service guide, independent of live host observations."""


def service_help(tool_definitions):
    return {
        'title': 'GPU Manager Agent 使用指南',
        'tools': tool_definitions,
        'workflow': [
            '首次连接先阅读 get_help；API key 绑定已注册工号，SSH 登录使用该用户登记的公钥。',
            '通过 get_resources / get_disks / get_weights / get_images / get_containers 检查环境。可通过 SSH 做环境准备，但 GPU 服务必须由本系统执行。',
            '希望立即执行时先调用 get_backfill_options，选择卡数与足够短的预计时长，再以 start_policy=immediate 提交 request_reservation；允许等待则使用 queue。',
            'request_reservation 必须包含 count、duration_minutes、purpose、cwd、script。系统到排期时自动执行可信 Bash 脚本，无需等待反向通知。',
            '保存响应中的排期 id 和 initial_task，轮询 get_schedule / get_tasks，并用 get_task_logs 查看输出。查询不会等待任务完成。',
            '预计时段内可用 submit_script 追加任务。任务不再需要资源时调用 release_reservation，随后停止其任务与保护。',
        ],
        'constraints': {
            'transport': 'MCP 只使用 https://服务器:8792/mcp；stdio 桥接的 GPU_MANAGER_URL 必须为 https://服务器:8792。保持证书验证，禁止 HTTP 和重定向。Web 可使用同一 8792 端口的 HTTP 或 HTTPS。',
            'root_and_internal': '仅本服务启动的内部空闲测试负载免于清理并有明确标记，正式排期会让出资源；其余进程（包括 Docker 内 root 进程）均须归属有效排期，否则将被清理。已结束排期保留为只读历史记录。',
            'identity': '使用自己的 API key；不得冒用其他工号或目录。注册至少提供一把公钥，停用账号会撤销访问及排期保护。合作管理，不提供恶意租户隔离。',
            'workdir': 'cwd 必须是已经存在且解析后位于 /home/工号 或其子目录下的绝对路径。GPU 进程工作目录（或容器归属）必须持续符合归属约定。',
            'execution': '真实占用 GPU 的 Agent 进程必须来自系统执行的任务，并使用响应分配的卡；自行通过 SSH 启动 GPU 服务不受保护。每 5 秒扫描，执行模式下违规进程会被停止并通过 wall 通知，不保证 Agent 收到。',
            'duration': '预计 1–360 分钟，尽量短；超过 6 小时须申请人工排期。grace_minutes 默认等于预计时长，范围 0 到预计时长。总执行时间不超过预计时长两倍且不超过 12 小时。',
            'overtime': '预计窗口内可以追加脚本；预计窗口结束后不接受新脚本，只保护最后运行批次。到 hard_end 强制结束剩余任务；不要依赖超时完成保存，请提前保存结果。',
            'priority': '人工优先：正常覆盖运行中 Agent 时给予至少 15 分钟，原截止更早则按原截止结束。共享人工排期收回独占时可立即取消 Agent 借用。',
            'backfill': '前序任务先安排，后续少卡任务可在不延误前序排期的窗口插空。预计时长必须完整落入窗口，宽限会被截短。查询仅为快照、不预留资源，immediate 提交重新检查，失败不排队；最终以响应 cards / end / hard_end 为准。',
            'scripts': 'script 是可信 Bash 脚本文本（不是本地文件路径），大小不超过 48 KiB，按申请用户执行。脚本继承 CUDA_VISIBLE_DEVICES、GPU_MANAGER_CARDS、GPU_MANAGER_TASK_ID、GPU_MANAGER_RESERVATION_ID。不要把密钥写进脚本或日志。',
            'docker': 'Docker 任务须携带 --label gpu-manager.task=$GPU_MANAGER_TASK_ID，仅使用 GPU_MANAGER_CARDS 指定的物理卡，并将工作目录按相同绝对路径挂入容器。普通或 --privileged 特权容器均须通过归属标签（gpu-manager.owner）、启动用户、/home/<工号> 挂载映射或进程工作目录识别归属，否则将被清理。',
            'visibility': '任务和日志默认限本人提交或在本人 home 子目录启动的任务；管理员可显式设置 scope=all 查看全部。普通用户仅管理自己的排期；其他用户排期用途隐藏。',
        },
        'units_and_results': {
            'request_duration': 'duration_minutes 和 grace_minutes 使用整数分钟。',
            'timestamps': 'start、end、hard_end、hard_deadline、observed_at、generated_at 使用 Unix 秒；窗口 max_expected_seconds / max_total_seconds 使用秒。',
            'availability': 'available_count 表示当前空闲卡数，不保证任意时长都可用；必须检查对应 options。最长总窗口仍受实际预计时长两倍限制。',
            'freshness': 'GPU 每 5 秒采样，插空查询拒绝失败或超过 15 秒的采样；磁盘和 Docker 清单每 5 分钟更新。检查采集时间和错误字段。',
            'errors': 'tools/call 返回 result.isError=true 时读取 content 中的原因。窗口变化可重新查询或改用 queue；不要在提交失败后自行启动 GPU 工作。',
        },
        'examples': [
            {'name': 'get_help', 'arguments': {}},
            {'name': 'get_backfill_options', 'arguments': {}},
            {'name': 'request_reservation', 'arguments': {
                'count': 2, 'duration_minutes': 20, 'grace_minutes': 10,
                'purpose': '特性验证', 'cwd': '/home/YOUR_EMPLOYEE_ID/work',
                'script': 'python verify.py', 'start_policy': 'immediate'}},
            {'name': 'get_tasks', 'arguments': {'reservation': 'RESERVATION_ID'}},
            {'name': 'get_task_logs', 'arguments': {'task': 'TASK_ID'}},
            {'name': 'release_reservation', 'arguments': {'id': 'RESERVATION_ID'}},
        ],
    }
