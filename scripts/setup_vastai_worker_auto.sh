#!/bin/bash
set -e

MASTER_IP="${1:-100.88.255.40}"
AUTH_KEY="${2:-${TAILSCALE_AUTHKEY}}"

echo ">>> [1] Starting Tailscaled in userspace mode..."
mkdir -p /var/run/tailscale /var/lib/tailscale /workspace/.hf_home
killall tailscaled socat celery 2>/dev/null || true
sleep 1

nohup tailscaled --tun=userspace-networking --statedir=/var/lib/tailscale --socket=/var/run/tailscale/tailscaled.sock > /tmp/tailscaled.log 2>&1 &
sleep 3

tailscale --socket=/var/run/tailscale/tailscaled.sock up --authkey="$AUTH_KEY" --hostname="vastai-worker-5070ti" --reset

echo ">>> [2] Setting up Socat tunnels to Master ($MASTER_IP)..."
grep -q "redis" /etc/hosts || echo "127.0.0.1 redis db minio" >> /etc/hosts
killall socat 2>/dev/null || true
sleep 1

nohup socat TCP-LISTEN:6379,fork,reuseaddr,bind=127.0.0.1 EXEC:"tailscale --socket=/var/run/tailscale/tailscaled.sock nc $MASTER_IP 6379" >/tmp/socat_redis.log 2>&1 &
nohup socat TCP-LISTEN:5432,fork,reuseaddr,bind=127.0.0.1 EXEC:"tailscale --socket=/var/run/tailscale/tailscaled.sock nc $MASTER_IP 5432" >/tmp/socat_db.log 2>&1 &
nohup socat TCP-LISTEN:9000,fork,reuseaddr,bind=127.0.0.1 EXEC:"tailscale --socket=/var/run/tailscale/tailscaled.sock nc $MASTER_IP 9000" >/tmp/socat_minio.log 2>&1 &
sleep 2

echo ">>> [3] Testing Redis connection..."
if nc -z -w 3 127.0.0.1 6379; then
    echo "✅ Redis is reachable via Tailscale!"
else
    echo "⚠️ Waiting for Redis tunnel..."
fi

echo ">>> [4] Cloning repository..."
cd /workspace
rm -rf AI_video_translation_system
git clone -b feature/admin-benchmark https://github.com/kaliber2602/AI_video_translation_system.git /workspace/AI_video_translation_system
cd /workspace/AI_video_translation_system

echo ">>> [5] Installing Python GPU worker packages..."
pip install --no-cache-dir celery redis psycopg2-binary demucs faster-whisper transformers sentencepiece edge-tts soundfile boto3 python-dotenv nvidia-cublas-cu12 nvidia-cudnn-cu12

echo ">>> [6] Configuring environment..."
SITE_PKGS=$(python3 -c "import site; print(site.getsitepackages()[0])" 2>/dev/null || echo "/venv/main/lib/python3.12/site-packages")
export LD_LIBRARY_PATH="$SITE_PKGS/nvidia/cublas/lib:$SITE_PKGS/nvidia/cudnn/lib:$LD_LIBRARY_PATH"
export HF_HOME="/workspace/.hf_home"
export PYTHONPATH="/workspace/AI_video_translation_system/backend:/workspace/AI_video_translation_system"

cat << 'EOF' > /workspace/AI_video_translation_system/.env
DATABASE_URL=postgresql://ai_video:ai_video@127.0.0.1:5432/ai_video
REDIS_URL=redis://127.0.0.1:6379/0
CELERY_BROKER_URL=redis://127.0.0.1:6379/0
CELERY_RESULT_BACKEND=redis://127.0.0.1:6379/0
JWT_SECRET_KEY=Kimchidoao_change_this_to_a_secure_random_key_in_production
JWT_ALGORITHM=HS256
STORAGE_MODE=s3
AWS_ACCESS_KEY_ID="${AWS_ACCESS_KEY_ID:-YOUR_AWS_ACCESS_KEY_ID}"
AWS_SECRET_ACCESS_KEY="${AWS_SECRET_ACCESS_KEY:-YOUR_AWS_SECRET_ACCESS_KEY}"
AWS_REGION=ap-southeast-2
AWS_S3_BUCKET=amzn-s3-vidnova-9497-663505294690-ap-southeast-2-an
S3_BUCKET_NAME=amzn-s3-vidnova-9497-663505294690-ap-southeast-2-an
WHISPER_DEVICE=cuda
TRANSLATION_DEVICE=cuda
WHISPER_COMPUTE_TYPE=int8_float16
DEMUCS_DEVICE=cuda
EOF

echo ">>> [7] Launching Celery Solo GPU Worker..."
cd /workspace/AI_video_translation_system/backend
set -a
source /workspace/AI_video_translation_system/.env
set +a

killall celery 2>/dev/null || true
sleep 1

nohup env PYTHONPATH="$PYTHONPATH" LD_LIBRARY_PATH="$LD_LIBRARY_PATH" HF_HOME="$HF_HOME" celery -A app.tasks.celery_app worker \
    --loglevel=info \
    -Q queue_media,queue_pipeline,queue_stt,queue_translate,queue_tts \
    -P solo \
    -Ofair \
    > /workspace/celery_worker.log 2>&1 &

sleep 4
echo "=== Celery Process Check ==="
ps aux | grep celery | grep -v grep || true

echo "=== Log Preview ==="
tail -n 25 /workspace/celery_worker.log || true
