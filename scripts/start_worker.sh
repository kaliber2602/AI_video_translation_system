#!/bin/bash
set -e

echo ">>> [1] Installing ffmpeg and missing python packages..."
apt-get update -qq && apt-get install -y -qq ffmpeg
pip install --no-cache-dir pydub aiofiles orjson passlib python-multipart accelerate librosa soundfile

echo ">>> [2] Starting Celery GPU Worker..."
cd /workspace/AI_video_translation_system/backend
SITE_PKGS=$(python3 -c "import site; print(site.getsitepackages()[0])" 2>/dev/null || echo "/usr/local/lib/python3.12/dist-packages")
export LD_LIBRARY_PATH="$SITE_PKGS/nvidia/cublas/lib:$SITE_PKGS/nvidia/cudnn/lib:$LD_LIBRARY_PATH"
export HF_HOME="/workspace/.hf_home"
export PYTHONPATH="/workspace/AI_video_translation_system/backend:/workspace/AI_video_translation_system"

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

sleep 5
echo "=== Celery Process ==="
ps aux | grep celery | grep -v grep || true

echo "=== Worker Log ==="
cat /workspace/celery_worker.log | tail -n 35
