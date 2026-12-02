# GPU Manager

A cooperative GPU scheduler for humans and agents, with an npu-top-inspired web panel, weekly calendar, resource and storage inventory, Docker listings, accounts, and audit logs. The service uses Python's standard library and expects Linux, NVIDIA drivers, OpenSSH and systemd; Docker support requires Docker.

## Running

```bash
python3 -m gpumanager serve --host 127.0.0.1 --port 8792
# Enforcement terminates GPU processes without a valid reservation/workdir.
python3 -m gpumanager serve --host 0.0.0.0 --port 8792 --cert /path/cert.pem --key /path/key.pem --enforce
```

With a certificate configured, port 8792 serves both HTTP and HTTPS for the Web UI. Without a certificate, only HTTP Web access is available. MCP requires `https://server:8792/mcp`; plaintext requests are rejected. The stdio bridge requires `GPU_MANAGER_URL=https://server:8792` and rejects redirects. Generated configuration and prompts always use HTTPS and port 8792, regardless of the browser URL.

The default state directory is `/var/lib/gpu-manager`; override it with the global `--state-dir` option. The initial administrator is `q00946761`, with a random password saved to `initial-admin.txt` with mode 0600. Set `GPU_MANAGER_INITIAL_PUBLIC_KEY=/path/workstation.pub` to register the initial SSH key. Registration creates a Linux account and `/home/employee/work`; existing external accounts are not adopted automatically.

```bash
sudo python3 -m gpumanager passwd employee
```

Passwords have no complexity requirements. Registration requires an OpenSSH public key; multiple named keys are supported and enabled users must retain at least one. Disabling an account empties its managed authorized_keys, expires its Linux account and revokes web/API credentials. Re-enabling restores registered keys. Application roles do not grant sudo. The initial administrator's role is immutable and unique. Web login sessions last 30 days; users sign in again after that, and disabling an account or changing its password revokes existing sessions immediately.

## Scheduling

Human reservations use half-hour durations, last at most 24 hours and start at most seven days ahead. Future bookings align to half-hour boundaries; immediate requests may start now. Sharing is the default. The original owner may evict borrowers or drain existing processes while blocking new ones. Human requests give running agents 15 minutes to leave, unless their existing deadline is sooner. Other human exclusive bookings cannot be overwritten.

An exclusive reservation with no observed use becomes shared after half its duration and at least one hour. The owner can reclaim exclusivity if no other human has booked overlapping shared time; agent borrowers are then cancelled immediately.

Earlier agent submissions are planned first. Later smaller jobs can backfill gaps only when their expected runtime fits and their hard deadline does not delay existing reservations. Adjacent GPU indices are preferred, followed by a common four-GPU NUMA group. Agents provide purpose, expected runtime (1–360 minutes), workdir and a trusted executable script. The system launches the script automatically. Grace cannot exceed the estimate, total runtime cannot exceed 12 hours, and backfill grace is capped by the next reservation. Additional scripts are accepted during the expected window; overtime protects only the last running batch until the hard deadline.

The collector scans every five seconds. Workdirs must be `/home/employee` itself or a subdirectory under `/home/employee/`. Human ownership follows this cooperative directory contract (and for Docker containers, explicit `gpu-manager.owner` labels, bind mounts, working directory, env, or non-root user; `--privileged` containers prioritize explicit labels, real launching user via `loginuid`/non-root UID, and process-level `cwd` including mount-mapped or direct `pwd`). Agent GPU workloads additionally require system execution. This is not hostile-tenant isolation. The enforcer rechecks PID identity and workdir using pidfd; sampling or persistence failures prevent enforcement for that scan. When a violating process is terminated, a `wall` terminal broadcast reports the kill reason, scheduling rules, current GPU occupancy and free cards, and how to book via Web/MCP.

## Agent MCP

On first connection, call `get_help` with no arguments. It returns the complete tool list, parameter descriptions and required fields, examples, workflow and agent constraints. The list reuses the `tools/list` definitions and requires no GPU observations. `initialize` directs agents to this guide. Valid credentials are required, as for other tools.

Generate an API key in the web panel. It binds the employee identity. Use stateless HTTPS JSON-RPC at `/mcp`, or the stdio bridge:

```bash
export GPU_MANAGER_URL=https://server:8792
export GPU_MANAGER_API_KEY=your-key
export GPU_MANAGER_CA=/path/server-cert.pem
python3 -m gpumanager mcp
```

Tools: `get_backfill_options`, `request_reservation`, `submit_script`, `get_tasks`, `get_task_logs`, `release_reservation`, `get_schedule`, `get_resources`, `get_weights`, `get_images`, `get_containers`, `get_disks`. Initialization uses protocol version `2025-11-25`. Clients must trust the server certificate.

### Immediate backfill

Call `get_backfill_options` without arguments. It reports `available_count`, `available_cards` and an `options` array:

| Field | Meaning |
| --- | --- |
| `count`, `cards` | GPU count and physical indices for this window |
| `max_expected_seconds` | Maximum estimate, capped at six hours |
| `max_total_seconds` | Window including grace, capped at twelve hours |
| `hard_deadline` | Mandatory Unix deadline for this window |
| `blocking_reservation` | Earlier reservation limiting the window, or null |

The query reserves nothing. `observed_at` and `generated_at` identify the snapshot. Failed or older-than-15-second samples are rejected. Existing reservations and observed GPU processes constrain availability. Shared human owners retain their reclaim rights. Total task runtime remains limited to twice its estimate, even if the reported window is longer.

Choose a count and estimate, then submit:

```json
{"count":4,"duration_minutes":30,"grace_minutes":30,"purpose":"feature validation","cwd":"/home/employee/work","script":"python verify.py","start_policy":"immediate"}
```

Submission rechecks availability under the scheduler lock and selects available cards again. The response's `cards` and `hard_end` are authoritative. Insufficient capacity returns a tool error without enqueueing a task. The default `start_policy` is `queue`, which permits waiting. Immediate means an immediate reservation; execution starts on the next runner scan.

Scripts receive `CUDA_VISIBLE_DEVICES`, `GPU_MANAGER_CARDS`, `GPU_MANAGER_TASK_ID` and `GPU_MANAGER_RESERVATION_ID`. Docker tasks must carry `--label gpu-manager.task=$GPU_MANAGER_TASK_ID`, restrict container GPUs to the assigned indices and mount the workdir at the same absolute path inside the container.

## Monitoring and audit

GPU observations refresh every five seconds; disk and Docker inventory every five minutes, with timestamps. Utilization is aggregated hourly, retained for 90 days, and displayed for the past week. Directory sizes do not verify model completeness. Idle capacity prefers an opportunistic vLLM service (`GPU_MANAGER_IDLE_MODE=auto`; `vllm` and `random` are also accepted): the root system service starts a container for `deepseek-flash` (DeepSeek-V4.1-Flash-1017; legacy `deepseek-v4-flash` and `deepseek-v4-flash-vision-exp` are still accepted; candidates `/data/weights/DeepSeek-V4.1-Flash` then `/data/weights/DeepSeek-V4.1-Flash-1017`). vLLM listens only on the internal `127.0.0.1:8800` (`GPU_MANAGER_IDLE_VLLM_INTERNAL_PORT`); an in-process DeepSeek-compatible proxy publishes the stable public `0.0.0.0:8799`, so clients switch only the base URL from `https://api.deepseek.com` to `http://server:8799`. OpenAI clients work on both root paths (`/chat/completions`, `/models`, `/responses`) and `/v1/...`; Anthropic clients use `http://server:8799/anthropic` (`/v1/messages`, with Claude model names mapped to `deepseek-flash`). `thinking` and `reasoning_effort` (none/low/high/max) are translated to vLLM thinking controls, responses expose `reasoning_content` plus cache-hit usage fields, and vision, tools and JSON output are native vLLM features. The default context is 1M (1048576, `GPU_MANAGER_IDLE_VLLM_MAX_MODEL_LEN` configurable), using the necessary levers from vLLM's DeepSeek-V4.1 H100 recipe: Engram CPU offload (~183 GiB pinned host memory), `--max-num-batched-tokens 4096`, 0.92 GPU memory utilization, the V2 model runner, expandable segments, the `{{SECRET_o2uiqxyb}}` tokenizer, and a data-parallel vision encoder (`--mm-encoder-tp-mode data`); the same settings apply to an 8×H20 96GB node. `deepseek-v4-pro`, beta/FIM, Files, Balance and Search/Fetch are out of scope. Clients may keep sending their DeepSeek API key; without `GPU_MANAGER_IDLE_VLLM_API_KEY` it is not checked, and when set it is enforced as vLLM's `--api-key`. The service starts only when tokenizer and all indexed weight shards exist, the vLLM image (default `vllm/vllm-openai:v0.33.0`) is present, ports 8799/8800 are free, and at least `GPU_MANAGER_IDLE_VLLM_MIN_CARDS` (default 8) cards have no reservation within `GPU_MANAGER_IDLE_VLLM_START_LEAD` (default 900 seconds). It stops the proxy and container `GPU_MANAGER_IDLE_VLLM_STOP_LEAD` (default 60 seconds) before a reservation, retries failed starts after `GPU_MANAGER_IDLE_VLLM_RETRY` (default 600 seconds), and validates only shard presence/size, not content hashes. A directory with aria2 control files, or cards still shown as occupied by non-internal processes, is not considered ready, because vLLM needs whole free devices. Missing weights, image, ports, or cards fall back to the synthetic load below, so a missing model never holds GPUs idle or triggers repeated downloads. A host firewall must allow 8799 if enabled; this project does not change firewall rules. After a service restart, the labelled container is adopted or removed and port 8799 stays fixed. Extra vLLM arguments go through `GPU_MANAGER_IDLE_VLLM_EXTRA_ARGS`.

The fallback rule: when fewer than 8 cards are idle, one explicitly synthetic `vllm-test-*` placeholder process is started on every currently unreserved idle card (never presented as real inference), runs for 30–120 minutes, and chooses a 73%–77% compute duty-cycle target (75% expected mean on participating GPUs, not the whole host) and 71%–90% HBM capacity target. CUDA events measure kernel execution time to determine the sleep interval; observed utilization may differ from the target. With all 8 cards idle, every placeholder is stopped and the real `dsv4.1` service is started; if that service cannot start, the placeholder path is used again. A new reservation stops only the placeholders on its cards and leaves the other idle cards occupied; if the real service is running, any reservation stops it within 60 seconds and placeholder load resumes on the unreserved cards. Expiry or an unexpected worker exit releases the whole placeholder batch. Enable `GPU_MANAGER_IDLE_LOAD=1`. Reservations preempt both modes. Dashed history represents internal utilization separately from real workloads. Only internal idle-load processes launched by this service are exempt from enforcement cleanup; all other GPU processes (including Docker and root external processes) must belong to a valid reservation or will be terminated. Unreserved external occupancy does not block reservation planning, while idle vLLM still avoids cards with observed non-internal processes. The public service address remains `0.0.0.0:8799`; no API key is required.

SIGTERM, SIGINT and SIGHUP handling records the sender and any traceable terminal/SSH ancestry. An independent `gpu-manager audit` process consumes auditd events with the `gpu_manager_signals` key for SIGKILL attribution. Auditd must be configured separately. Unknown sources remain unknown; root can stop or change these services.

## Validation

```bash
python -m unittest discover -s tests -v
```

Tests cover bounded backfill, availability snapshots and submission conflicts, parallel scheduling, human preemption, idle sharing, reclaim, workdir ownership, credential revocation and audit parsing. Host execution and browser validation require separate integration checks.

## Web and deployment

The calendar expands seven days together with week navigation. `/?view=schedule` links directly to it. Separate start/end date and time inputs, duration-to-end calculation, immediate start, live conflict checks, reservation edits and withdrawals are supported. Failed edits preserve the original booking. The automatic tasks page provides status and output logs. API key creation also generates a copyable agent-configuration prompt containing the secret; it directs the agent to fetch the world-readable public certificate `/etc/gpu-manager/server.crt` over the signed-in user's SSH account (also downloadable at `/server.crt`) and is cleared when leaving the account page. Clients must trust the server CA explicitly.

Run `deploy/install.sh` from `/workspace/scripts/q00946761/gpu-manager`, with `gpu-manager.tar`, `initial.pub` and `GPU_MANAGER_HOST`. Application: `/opt/gpu-manager`; state: `/var/lib/gpu-manager`; TLS/config: `/etc/gpu-manager`; services: `gpu-manager` and `gpu-manager-audit`. Registration grants docker and gpu-data groups; ACLs grant shared /data write access. Correct server/client time is required.

For restricted networks, download distribution-matching packages locally, verify SHA256 against package metadata and upload them. The installer supports `libauparse0.deb` and `auditd.deb` in its working directory; unrelated broken system packages are not automatically repaired. CUDA 12.8 nvcc is required (adjust the path for another installation).

```bash
cd /workspace/scripts/q00946761/gpu-manager
GPU_MANAGER_HOST=server-ip bash install.sh
systemctl status gpu-manager gpu-manager-audit
```

Systemd enforces task runtime independently; enforcement and container cleanup use a five-second scan, so observed state transitions have scan latency. Only internal idle-load processes launched by this service are exempt from enforcement; all other GPU processes (including root and Docker processes) are governed by reservations. Passing covered scenarios does not establish long-term production reliability.

The utilization history page supports minute, hour and day resolution with custom time ranges in Asia/Shanghai. Minute data is retained for one day, hourly data for one week, and daily averages indefinitely. Averages are weighted by sample count. Existing hourly data is migrated; minute observations begin after upgrade. Automatic occupancy has a separate series; device memory reflects actual usage.

Human and Agent reservations remain as read-only history after completion, expiry, cancellation, or preemption. Web and MCP reject changes to ended reservations. The calendar includes history; the record list defaults to all records, newest creation first, with 20 records per page.

The storage & weights view automatically collapses suspected missing weight directories (missing `config.json` or missing weight shards) under an expandable disclosure, infers HuggingFace / ModelScope hub associations with clickable `HF` / `MS` badges and jump links per model row, and supports fuzzy search, `org/model` lookup, and `hf`/`ms` filtering. Its built-in HuggingFace (including `hf-mirror.com`) and ModelScope download channel saves all weights strictly under `/data/weights/<subdir>`: users supply a model URL, repository ID, or search keyword; the service resolves the file manifest and download method, checks local `/data/weights/` directories by weight files and `config.json` to block redundant downloads or resume incomplete ones, evaluates target filesystem free space (accounting for existing files, partial checkpoints, and other active downloads), accelerates downloads with multi-threaded HTTP Range segments, supports automatic chunk- and file-level resume (`.part`, `.part.meta.json`, and `.gpu-manager-download.incomplete` compatible with idle vLLM readiness), and automatically verifies SHA-256 / Git SHA-1 checksums, `model.safetensors.index.json`, and `config.json`. Restricted hosts may configure `GPU_MANAGER_WEIGHT_PROXY` (comma-separated multi-proxy list, or standard `HTTPS_PROXY`/`HTTP_PROXY`), `GPU_MANAGER_WEIGHTS_DIR`, `GPU_MANAGER_HF_ENDPOINT`, and `GPU_MANAGER_MS_ENDPOINT` in `/etc/gpu-manager/service.env`. The web panel also provides a shared multi-proxy egress pool where users can manually enter and persist additional proxies (strictly redacted in UI and logs, with live latency tests) to stripe download chunks across multiple proxies in parallel for higher aggregate bandwidth with automatic cooldown failover; access tokens remain memory-only.

The Docker view adds a vLLM (and general Docker) image download channel with 10 built-in free public Docker mirrors plus official Docker Hub fallback, live OCI v2 manifest probing, custom mirror management, and vLLM tag presets/discovery. It supports both multi-proxy parallel OCI layer pulling (with SHA-256 verification and streaming `docker load`) and native `docker pull` mirror failover with automatic re-tagging to canonical image names. It also provides automated and on-demand Docker cleanup (viewable by all users, configurable and executable by administrators): scheduled or manual pruning of `exited`/`dead` containers finished more than 7 days ago (configurable) and unused images, never using `--force`, while protecting active/recent containers, the idle vLLM container and default image, in-flight pulls, newly created images within a grace period, and user-defined glob rules, with full audit history.
