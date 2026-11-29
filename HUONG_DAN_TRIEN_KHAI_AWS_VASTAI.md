# 🚀 HƯỚNG DẪN TRIỂN KHAI HỆ THỐNG HYBRID CHUẨN HÓA
## (AWS EC2 MASTER + VAST.AI GPU WORKER QUA TAILSCALE & AWS S3)

Tài liệu này chuẩn hóa toàn bộ quy trình vận hành và cung cấp **hướng dẫn "nhấn từng nút một" (Step-by-step & Click-by-click)** để bất kỳ ai cũng có thể triển khai hệ thống **VidNova AI Video Translation System** từ đầu một cách trơn tru 100%.

---

## 🏗️ 1. TỔNG QUAN KIẾN TRÚC THỰC TẾ ĐÃ HOÀN THIỆN

```
                                    🌐 NGƯỜI DÙNG TRUY CẬP
                                      http://<EC2_PUBLIC_IP>
                                                │
                                                ▼
┌────────────────────────────────────────────────────────────────────────────────────────┐
│                              AWS EC2 - MASTER NODE                                     │
│  • Public IP: 56.10.139.17 (Singapore ap-southeast-1)                                  │
│  • Tailscale Mesh IP: 100.90.113.102                                                  │
│                                                                                        │
│  [Docker Compose Stack: 7 Containers]                                                  │
│  ├── vidnova-master-frontend    : Cổng 80 (React Vite, Nginx Web UI)                   │
│  ├── vidnova-master-backend     : Cổng 8000 (FastAPI Core, Video Pipeline API)         │
│  ├── vidnova-master-db          : Cổng 5432 (PostgreSQL 16, User & Video DB)           │
│  ├── vidnova-master-redis       : Cổng 6379 (Redis 7 Broker & Result Backend)         │
│  ├── vidnova-master-minio       : Cổng 9000/9001 (MinIO S3 Compatible Engine)          │
│  ├── vidnova-master-prometheus  : Cổng 9090 (Hệ thống giám sát hiệu năng)              │
│  └── vidnova-master-grafana     : Cổng 3001 (Trực quan hóa đồ thị máy chủ)             │
│                                                                                        │
│  [AWS S3 Cloud Storage Bucket]                                                         │
│  └── amzn-s3-vidnova-9497-663505294690-ap-southeast-2-an                               │
└─────────────────────────────────────────▲──────────────────────────────────────────────┘
                                          │
                         Đường hầm Tailscale VPN (Userspace Mode)
                        Forward TCP: 6379 (Redis), 5432 (DB), 9000 (S3)
                                          │
┌─────────────────────────────────────────▼──────────────────────────────────────────────┘
│                             VAST.AI - GPU WORKER NODE                                  │
│  • Card đồ họa: NVIDIA RTX 5070 Ti / RTX 5090 / RTX 4090 / RTX 3090 (>= 16GB VRAM)     │
│  • Môi trường: Docker Container (PyTorch 2.6 / CUDA 12.8 / CUDA 13.x)                  │
│                                                                                        │
│  [Celery AI Worker Stack (Pool Solo, Tự Động Xử Lý Đa Tác Vụ GPU)]                     │
│  ├── 1. Tải Video gốc trực tiếp từ AWS S3 (Bucket đồng bộ đa vùng)                    │
│  ├── 2. Tách giọng nói & nhạc nền: Demucs (Chạy GPU CUDA cực nhanh ~13s)              │
│  ├── 3. Nhận dạng giọng nói (STT): Faster-Whisper (CUDA int8_float16)                 │
│  ├── 4. Dịch thuật đa ngôn ngữ: NLLB-200-1.3B (HuggingFace Transformers trên CUDA)     │
│  ├── 5. Lồng tiếng tự động (TTS): Edge-TTS Neural Voice                                │
│  ├── 6. Muxing & Ghép video: FFmpeg kết hợp video + audio đã dub                      │
│  └── 7. Tự động tải thành phẩm lên AWS S3 và dọn dẹp bộ nhớ đệm                       │
└────────────────────────────────────────────────────────────────────────────────────────┘
```

---

## 📌 BƯỚC 1: KHỞI ĐỘNG HOẶC TRIỂN KHAI MASTER NODE TRÊN AWS EC2

Tùy vào trạng thái máy AWS EC2 của bạn, chọn **Trường hợp A** (máy đã cài sẵn, chỉ cần bật lại) hoặc **Trường hợp B** (cài mới từ đầu trên máy EC2 trắng tinh):

---

### TRƯỜNG HỢP A: Máy AWS EC2 đã có sẵn (Đang bị Stop hoặc Docker chưa chạy)

#### 1. Bật máy ảo trên AWS Console:
- Truy cập AWS EC2 Console $\rightarrow$ Chọn Instance của bạn $\rightarrow$ Nhấn **Instance state** $\rightarrow$ Chọn **Start instance**.
- Đợi 30 giây đến 1 phút khi trạng thái chuyển sang **Running**.
- *Lưu ý:* Nếu bạn không dùng Elastic IP (IP cố định), sau mỗi lần Start máy, AWS sẽ cấp một **Public IP mới**. Hãy copy địa chỉ Public IP mới này (ví dụ: `56.10.139.17`).

#### 2. SSH vào máy EC2:
```bash
ssh -i "your-ec2-key.pem" ubuntu@<PUBLIC_IP_MỚI>
```

#### 3. Bật hoặc kiểm tra Tailscale VPN:
```bash
# Kiểm tra Tailscale đã bật chưa
sudo tailscale status

# Nếu chưa kết nối, bật lại bằng lệnh:
sudo tailscale up --authkey="<YOUR_TAILSCALE_AUTHKEY>"

# Lấy địa chỉ IP Tailscale của Master:
tailscale ip -4
```
👉 *Ghi lại IP Tailscale này (ví dụ: `100.90.113.102`) để Worker Vast.ai kết nối tới.*

#### 4. Bật cụm Docker Compose Master:
```bash
cd AI_video_translation_system

# Khởi động lại toàn bộ 7 container
sudo docker compose -f docker-compose.master.yml up -d

# Kiểm tra trạng thái các container:
sudo docker compose -f docker-compose.master.yml ps
```
*Kết quả thấy cả 7 container (`frontend`, `backend`, `db`, `redis`, `minio`, `prometheus`, `grafana`) ở trạng thái `running` hoặc `healthy` là Master đã sẵn sàng!*

---

### TRƯỜNG HỢP B: Triển khai mới hoàn toàn từ đầu trên máy ảo AWS EC2 trắng tinh

#### 1. Tạo Instance trên AWS Console:
- **AMI:** Ubuntu Server 22.04 LTS (HVM), SSD Volume Type.
- **Instance Type:** `t3.medium` (2 vCPU, 4GB RAM) hoặc `t3.large`.
- **Dung lượng ổ cứng (Storage):** Tối thiểu **40 GB GP3** (để chứa Docker layers).
- **Security Group (Inbound Rules):**
  | Type | Port Range | Source | Mục đích |
  | :--- | :--- | :--- | :--- |
  | **SSH** | 22 | My IP (hoặc 0.0.0.0/0) | Quản trị từ xa |
  | **HTTP** | 80 | 0.0.0.0/0 | Giao diện Web VidNova |
  | **HTTPS** | 443 | 0.0.0.0/0 | Giao diện Web SSL |
  | **Custom UDP** | 41641 | 0.0.0.0/0 | Cổng Tailscale Direct WireGuard |

*(Không cần mở cổng Redis 6379, DB 5432 ra ngoài Internet vì Worker sẽ giao tiếp qua VPN Tailscale).*

#### 2. SSH vào EC2 và Clone mã nguồn:
```bash
ssh -i "your-ec2-key.pem" ubuntu@<EC2_PUBLIC_IP>

# Clone mã nguồn
git clone https://github.com/<your-repo>/AI_video_translation_system.git
cd AI_video_translation_system
```

#### 3. Cài đặt Tailscale trên Master:
```bash
# Cài đặt Tailscale chính thức
curl -fsSL https://tailscale.com/install.sh | sh

# Kết nối vào mạng Tailscale Mesh
sudo tailscale up --authkey="<YOUR_TAILSCALE_AUTHKEY>"

# Lấy địa chỉ IP Tailscale IPv4 của Master:
tailscale ip -4
```
👉 *Lưu lại IP này (ví dụ: `100.90.113.102`).*

#### 4. Cấu hình file `.env` trên Master:
```bash
cp .env.example .env
nano .env
```
Đảm bảo các biến sau được thiết lập đúng:
```env
JWT_SECRET_KEY=Kimchidoao_change_this_to_a_secure_random_key_in_production
JWT_ALGORITHM=HS256
STORAGE_MODE=s3
AWS_ACCESS_KEY_ID=YOUR_AWS_ACCESS_KEY_ID
AWS_SECRET_ACCESS_KEY=YOUR_AWS_SECRET_ACCESS_KEY
AWS_REGION=ap-southeast-2
AWS_S3_BUCKET=amzn-s3-vidnova-9497-663505294690-ap-southeast-2-an
S3_BUCKET_NAME=amzn-s3-vidnova-9497-663505294690-ap-southeast-2-an
```

#### 5. Kích hoạt toàn bộ cụm dịch vụ Master:
```bash
chmod +x scripts/*.sh

# Chạy script tự động cài đặt Docker, Certbot và build container:
./scripts/deploy_master.sh <EC2_PUBLIC_IP>
```
*(Nếu bạn chưa có tên miền riêng, chỉ cần truyền IP công cộng của EC2, script sẽ tự cấu hình Nginx chạy qua HTTP cổng 80).*

Sau khi chạy xong, kiểm tra lại:
```bash
sudo docker compose -f docker-compose.master.yml ps
```
Mở trình duyệt truy cập: `http://<EC2_PUBLIC_IP>/` bạn sẽ thấy màn hình đăng nhập VidNova!

---

## 📌 BƯỚC 2: THUÊ MÁY GPU TRÊN VAST.AI (NHẤN TỪNG NÚT MỘT)

Thực hiện lần lượt các thao tác sau trên giao diện Web Vast.ai:

1. **Đăng nhập:** Truy cập [https://cloud.vast.ai/create/](https://cloud.vast.ai/create/).
2. **Chọn Template:**
   - Nhấn vào mục **EDIT IMAGE & CONFIG** (hoặc nút **Change** ở mục Template).
   - Chọn template **PyTorch** (khuyên dùng bản chuẩn `pytorch/pytorch:latest` hoặc bản có sẵn CUDA 12.x/13.x).
   - Nhấn **Select**.
3. **⚠️ QUAN TRỌNG NHẤT - Kéo thanh Disk Space:**
   - Tìm mục **Disk Space** (dung lượng ổ cứng gán cho máy).
   - Mặc định là `16 GB` (sẽ bị báo động đỏ 99% khi tải model NLLB và Demucs).
   - **Kéo thanh trượt lên: 50 GB đến 80 GB** (Chi phí chỉ tăng khoảng $0.002/giờ).
4. **Bộ lọc GPU:**
   - Tại thanh tìm kiếm hoặc bộ lọc bên trái:
     - Tích chọn GPU có **VRAM >= 16 GB** (Ví dụ: `RTX 5070 Ti`, `RTX 4090`, `RTX 3090`, `RTX 5090`).
     - Chọn máy có tốc độ mạng tốt (> 200 Mbps).
5. **Bấm thuê (Rent):**
   - Nhấn nút xanh **RENT** tại dòng máy bạn ưng ý (giá thông thường từ $0.3 - $0.5/hr).
6. **Lấy lệnh kết nối SSH:**
   - Chuyển sang tab **Instances** ở menu bên trái.
   - Đợi 1 - 2 phút khi trạng thái chuyển sang màu xanh **Running**.
   - Bấm nút **CONNECT** (hoặc biểu tượng SSH) và copy toàn bộ dòng lệnh SSH.
   - *Ví dụ:* `ssh -p 12345 root@ssh6.vast.ai -L 8080:localhost:8080`

---

## 📌 BƯỚC 3: KÍCH HOẠT GPU WORKER CHỈ VỚI 1 LỆNH (HOẶC 1 LẦN DÁN)

Mở terminal trên máy tính của bạn, dán lệnh SSH vừa copy để vào bên trong Vast.ai.

### Cách A: Chạy Script Tự Động Hóa Có Sẵn (Khuyên Dùng)

Chạy tuần tự 3 lệnh sau:
```bash
# 1. Clone mã nguồn về máy Vast.ai
git clone https://github.com/<your-repo>/AI_video_translation_system.git /workspace/AI_video_translation_system
cd /workspace/AI_video_translation_system

# 2. Cấp quyền thực thi
chmod +x scripts/*.sh

# 3. Kích hoạt toàn bộ Worker bằng 1 lệnh duy nhất:
./scripts/deploy_vastai_worker.sh 100.90.113.102 "<YOUR_TAILSCALE_AUTHKEY>"
```

---

### Cách B: Copy - Dán Trực Tiếp 1 Khối Lệnh Hoàn Chỉnh (One-Shot Paste)

Nếu bạn vừa mở một máy Vast.ai hoàn toàn mới và muốn chạy ngay lập tức mà không cần gõ nhiều lần, hãy **copy toàn bộ khối lệnh bên dưới và dán vào terminal Vast.ai**:

```bash
# ==============================================================================
# KHỐI LỆNH TỰ ĐỘNG THIẾT LẬP HOÀN CHỈNH VAST.AI GPU WORKER
# ==============================================================================
MASTER_IP="100.90.113.102"
AUTH_KEY="<YOUR_TAILSCALE_AUTHKEY>"

echo ">>> 1. Cài đặt các gói công cụ mạng..."
apt-get update -qq >/dev/null 2>&1
apt-get install -y -qq socat curl netcat-openbsd psmisc procps git >/dev/null 2>&1
command -v tailscale >/dev/null 2>&1 || curl -fsSL https://tailscale.com/install.sh | sh

echo ">>> 2. Khởi động Tailscale Userspace Daemon..."
mkdir -p /var/run/tailscale /var/lib/tailscale /workspace/.hf_home
killall tailscaled socat celery 2>/dev/null || true
nohup tailscaled --tun=userspace-networking --statedir=/var/lib/tailscale --socket=/var/run/tailscale/tailscaled.sock > /tmp/tailscaled.log 2>&1 &
sleep 3

tailscale --socket=/var/run/tailscale/tailscaled.sock up --authkey="$AUTH_KEY" --hostname="vastai-gpu-worker" --reset

echo ">>> 3. Mở kênh Socat Port Forwarding tới Master ($MASTER_IP)..."
grep -q "redis" /etc/hosts || echo "127.0.0.1 redis db minio" >> /etc/hosts
nohup socat TCP-LISTEN:6379,fork,reuseaddr,bind=127.0.0.1 EXEC:"tailscale --socket=/var/run/tailscale/tailscaled.sock nc $MASTER_IP 6379" >/tmp/socat_redis.log 2>&1 &
nohup socat TCP-LISTEN:5432,fork,reuseaddr,bind=127.0.0.1 EXEC:"tailscale --socket=/var/run/tailscale/tailscaled.sock nc $MASTER_IP 5432" >/tmp/socat_db.log 2>&1 &
nohup socat TCP-LISTEN:9000,fork,reuseaddr,bind=127.0.0.1 EXEC:"tailscale --socket=/var/run/tailscale/tailscaled.sock nc $MASTER_IP 9000" >/tmp/socat_minio.log 2>&1 &
sleep 2

echo ">>> 4. Cài đặt thư viện tăng tốc GPU (cuBLAS cu12, Demucs, Whisper, Transformers)..."
pip install --no-cache-dir nvidia-cublas-cu12 nvidia-cudnn-cu12 celery redis psycopg2-binary demucs faster-whisper transformers sentencepiece edge-tts soundfile boto3 python-dotenv >/dev/null 2>&1

# Định vị đường dẫn CUDA 12
SITE_PKGS=$(python3 -c "import site; print(site.getsitepackages()[0])" 2>/dev/null || echo "/venv/main/lib/python3.12/site-packages")
export LD_LIBRARY_PATH="$SITE_PKGS/nvidia/cublas/lib:$SITE_PKGS/nvidia/cudnn/lib:$LD_LIBRARY_PATH"
export HF_HOME="/workspace/.hf_home"

echo ">>> 5. Thiết lập file .env cho Worker..."
cd /workspace
cat << 'EOF' > /workspace/.env
DATABASE_URL=postgresql://ai_video:ai_video@127.0.0.1:5432/ai_video
REDIS_URL=redis://127.0.0.1:6379/0
CELERY_BROKER_URL=redis://127.0.0.1:6379/0
CELERY_RESULT_BACKEND=redis://127.0.0.1:6379/0
JWT_SECRET_KEY=Kimchidoao_change_this_to_a_secure_random_key_in_production
JWT_ALGORITHM=HS256
STORAGE_MODE=s3
AWS_ACCESS_KEY_ID=YOUR_AWS_ACCESS_KEY_ID
AWS_SECRET_ACCESS_KEY=YOUR_AWS_SECRET_ACCESS_KEY
AWS_REGION=ap-southeast-2
AWS_S3_BUCKET=amzn-s3-vidnova-9497-663505294690-ap-southeast-2-an
S3_BUCKET_NAME=amzn-s3-vidnova-9497-663505294690-ap-southeast-2-an
WHISPER_DEVICE=cuda
TRANSLATION_DEVICE=cuda
WHISPER_COMPUTE_TYPE=int8_float16
DEMUCS_DEVICE=cuda
EOF

echo ">>> 6. Khởi động Celery GPU Worker..."
set -a; source /workspace/.env; set +a
nohup env LD_LIBRARY_PATH="$LD_LIBRARY_PATH" HF_HOME="$HF_HOME" celery -A backend.app.tasks.celery_app worker \
    --loglevel=info \
    -Q queue_media,queue_pipeline,queue_stt,queue_translate,queue_tts \
    -P solo \
    -Ofair \
    > /workspace/celery_worker.log 2>&1 &

sleep 3
echo "=============================================================================="
echo "🎉 HOÀN TẤT CÀI ĐẶT! CELERY GPU WORKER ĐANG CHẠY NGẦM."
echo "👉 Để xem log xử lý Video thời gian thực: tail -f /workspace/celery_worker.log"
echo "=============================================================================="
```

---

## 📌 BƯỚC 4: THEO DÕI LOG & TRẢI NGHIỆM TRÊN WEB UI

### 4.1. Xem log Celery Worker trên Vast.ai
Trong terminal Vast.ai, gõ:
```bash
tail -f /workspace/celery_worker.log
```
Khi khởi động thành công, màn hình sẽ hiển thị 5 tasks sẵn sàng nhận việc:
```text
[tasks]
  . backend.app.tasks.video_tasks.task_dub_mux_step
  . backend.app.tasks.video_tasks.task_extract_audio_step
  . backend.app.tasks.video_tasks.task_generate_tts_step
  . backend.app.tasks.video_tasks.task_transcribe_step
  . backend.app.tasks.video_tasks.task_translate_step

[ready] celery@vastai-gpu-worker ready.
```

### 4.2. Trải nghiệm dịch Video thực tế
1. Mở trình duyệt web truy cập: **`http://56.10.139.17/`**
2. Đăng nhập tài khoản quản trị:
   - **Email:** `admin@vidnova.com`
   - **Mật khẩu:** `Admin@123456`
3. Nhấp vào nút **Tải video lên (Upload Video)**:
   - Chọn một video ngắn (mp4, 15s - 1 phút).
   - Chọn ngôn ngữ đích (ví dụ: Tiếng Việt `vi_VN` hoặc Tiếng Anh `en_XX`).
   - Bấm **Bắt đầu dịch (Start Translation)**.
4. Nhìn sang màn hình terminal của Vast.ai:
   - **Demucs** tách vocal chỉ mất **~13 giây** trên CUDA.
   - **Faster-Whisper** nhận dạng giọng nói tự động.
   - **NLLB-200** nạp vào VRAM và dịch phụ đề.
   - **Edge-TTS** lồng tiếng và **FFmpeg** ghép video thành phẩm.
5. Sau khi hoàn thành, video tự động xuất hiện trên Web UI để bạn xem trực tiếp hoặc tải về máy!

---

## 🛠️ BẢNG XỬ LÝ SỰ CỐ & KINH NGHIỆM THỰC CHIẾN

| Hiện tượng | Nguyên nhân thực tế | Cách giải quyết triệt để |
| :--- | :--- | :--- |
| **Báo động đỏ Container Disk 99% - 100% trên Vast.ai** | Do khi thuê máy để mặc định 16GB, trong khi model NLLB 1.3B (~5.5GB) + Demucs wav tạm chiếm dung lượng. | **Lúc thuê máy, luôn kéo thanh Disk Space lên 50GB - 80GB.** Khi xử lý xong, hệ thống tự động dọn dẹp và đĩa sẽ hạ về bình thường. |
| **Lỗi `Library libcublas.so.12 is not found`** | Bản Docker PyTorch trên Vast.ai chạy CUDA 13.x/12.8 thiếu liên kết thư viện CUDA 12 cho CTranslate2. | Script đã tự động chạy: `pip install nvidia-cublas-cu12 nvidia-cudnn-cu12` và export `LD_LIBRARY_PATH`. |
| **Lỗi `tailscale0 failed: /dev/net/tun does not exist`** | Container Docker của Vast.ai không có quyền kernel tạo card mạng ảo TUN. | Khởi động `tailscaled` với cờ `--tun=userspace-networking` và dùng `socat` để chuyển tiếp cổng. |
| **Lỗi `Original video file not found for video #X`** | Worker và Master khác máy chủ vật lý, không dùng chung thư mục ổ cứng. | File `backend/app/tasks/video_tasks.py` đã được tích hợp hàm `resolve_video_input_path()` tự động tải video từ **AWS S3** về khi worker nhận task. |
| **Lỗi Redis: `No space left on device` trên Master** | Ổ cứng EC2 bị đầy do Docker cache build image. | Trên EC2 chạy: `sudo docker system prune -af` để dọn dẹp giải phóng hàng chục GB ổ cứng. |

---

## 💰 QUẢN LÝ CHI PHÍ TỐI ƯU
- **Vast.ai:** Chỉ bật khi cần chạy dịch video hoặc biểu diễn demo. Khi dùng xong, vào trang Vast.ai bấm **Stop Instance** (chỉ tốn ~$0.005/ngày lưu disk) hoặc bấm **Destroy** (xóa hoàn toàn, tốn 0 đồng).
- **AWS EC2 & S3:** Lưu trữ cơ sở dữ liệu, tài khoản và toàn bộ video thành phẩm an toàn 24/7.
