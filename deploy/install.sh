#!/usr/bin/env bash
set -euo pipefail
cd /workspace/scripts/q00946761/gpu-manager
export DEBIAN_FRONTEND=noninteractive
if ! command -v auditctl >/dev/null || ! command -v setfacl >/dev/null; then
 if [ -f auditd.deb ] && [ -f libauparse0.deb ]; then
  dpkg -i libauparse0.deb auditd.deb
 else
  apt-get -o Acquire::Retries=1 -o Acquire::http::Timeout=20 update
  apt-get --no-remove -o Acquire::Retries=1 -o Acquire::http::Timeout=20 install -y auditd acl
 fi
fi
getent group gpu-data >/dev/null || groupadd gpu-data
getent group docker >/dev/null || groupadd docker
# Grant shared data access without changing existing ownership.
setfacl -m g:gpu-data:rwx /data
setfacl -d -m g:gpu-data:rwx /data
setfacl -R -P -m g:gpu-data:rwX /data
find /data -type d -exec setfacl -m d:g:gpu-data:rwx {} +
mkdir -p /opt/gpu-manager /var/lib/gpu-manager /etc/gpu-manager
chmod 700 /var/lib/gpu-manager
chmod 755 /etc/gpu-manager
tar -xf gpu-manager.tar -C /opt/gpu-manager
install -m 644 initial.pub /etc/gpu-manager/initial.pub
cd /opt/gpu-manager
python3 -m unittest discover -s tests -q
/usr/local/cuda-12.8/bin/nvcc -O2 -arch=sm_90 native/idle_load.cu -o gpu-idle-test
if [ ! -f /etc/gpu-manager/server.key ]; then
 openssl req -x509 -newkey rsa:3072 -nodes -days 365 -keyout /etc/gpu-manager/server.key -out /etc/gpu-manager/server.crt -subj '/CN=GPU Manager' -addext "subjectAltName=IP:${GPU_MANAGER_HOST},IP:127.0.0.1,DNS:localhost" -addext 'basicConstraints=critical,CA:TRUE,pathlen:0'
fi
chmod 600 /etc/gpu-manager/server.key
chmod 644 /etc/gpu-manager/server.crt
if [ ! -f /etc/gpu-manager/service.env ]; then
 printf '%s\n' 'GPU_MANAGER_INITIAL_PUBLIC_KEY=/etc/gpu-manager/initial.pub' 'GPU_MANAGER_IDLE_LOAD=1' 'GPU_MANAGER_IDLE_MODE=auto' 'GPU_MANAGER_IDLE_VLLM_PORT=8799' 'GPU_MANAGER_IDLE_VLLM_INTERNAL_PORT=8800' 'GPU_MANAGER_IDLE_VLLM_SERVED_NAME=deepseek-flash' 'GPU_MANAGER_IDLE_VLLM_MODEL=/data/weights/DeepSeek-V4.1-Flash:/data/weights/DeepSeek-V4.1-Flash-1017' 'GPU_MANAGER_IDLE_VLLM_MAX_MODEL_LEN=1048576' 'GPU_MANAGER_IDLE_VLLM_GPU_MEMORY_UTILIZATION=0.92' > /etc/gpu-manager/service.env
fi
chmod 600 /etc/gpu-manager/service.env
cat > /etc/systemd/system/gpu-manager.service <<'UNIT'
[Unit]
Description=GPU Manager cooperative scheduler
After=network.target docker.service
[Service]
Type=simple
WorkingDirectory=/opt/gpu-manager
EnvironmentFile=/etc/gpu-manager/service.env
ExecStart=/usr/bin/python3 -m gpumanager serve --host 0.0.0.0 --port 8792 --cert /etc/gpu-manager/server.crt --key /etc/gpu-manager/server.key --enforce
Restart=always
RestartSec=3
KillMode=control-group
TimeoutStopSec=15
[Install]
WantedBy=multi-user.target
UNIT
cat > /etc/audit/rules.d/gpu-manager.rules <<'RULE'
-a always,exit -F arch=b64 -S kill,tkill,tgkill -k gpu_manager_signals
RULE
augenrules --load
cat > /etc/systemd/system/gpu-manager-audit.service <<'UNIT'
[Unit]
Description=GPU Manager independent signal auditor
After=auditd.service gpu-manager.service
[Service]
Type=simple
WorkingDirectory=/opt/gpu-manager
ExecStart=/usr/bin/python3 -m gpumanager audit
Restart=always
RestartSec=3
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now gpu-manager.service gpu-manager-audit.service
systemctl is-active gpu-manager.service gpu-manager-audit.service
