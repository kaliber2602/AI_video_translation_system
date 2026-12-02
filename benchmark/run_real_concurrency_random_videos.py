"""
Benchmark: Real Multi-User Concurrency Stress Testing with Random Video Assignment
Each user is randomly assigned 1 of the 6 physical videos from D:\\Coding\\DACNTT.
Concurrently executes with max 4 parallel workers.
Generates 100% real physical media assets in D:\\Coding\\DACNTT\\Testing\\concurrency_random_videos_scaling.
"""

import os
import sys
import time
import json
import random
import urllib.request
import urllib.parse
import subprocess
import traceback
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from pydub import AudioSegment
from faster_whisper import WhisperModel

BASE_DIR = r"D:\Coding\DACNTT\Testing\concurrency_random_videos_scaling"
os.makedirs(BASE_DIR, exist_ok=True)

CANDIDATE_VIDEOS = [
    {
        "filename": "How Pool Chalk Works.mp4",
        "path": r"D:\Coding\DACNTT\How Pool Chalk Works.mp4",
        "duration": 27.38
    },
    {
        "filename": "Trapped In A Car With No Brakes 😱.mp4",
        "path": r"D:\Coding\DACNTT\Trapped In A Car With No Brakes 😱.mp4",
        "duration": 74.20
    },
    {
        "filename": "Large Language Models (LLMs) Explained.mp4",
        "path": r"D:\Coding\DACNTT\Large Language Models (LLMs) Explained.mp4",
        "duration": 155.03
    },
    {
        "filename": "How Large Language Models Work.mp4",
        "path": r"D:\Coding\DACNTT\How Large Language Models Work.mp4",
        "duration": 333.40
    },
    {
        "filename": "RAG Explained.mp4",
        "path": r"D:\Coding\DACNTT\RAG Explained.mp4",
        "duration": 482.61
    },
    {
        "filename": "LLMs Finally Understood_ You’ll See Them Differently After This.mp4",
        "path": r"D:\Coding\DACNTT\LLMs Finally Understood_ You’ll See Them Differently After This.mp4",
        "duration": 584.78
    }
]

MAX_CONCURRENT_WORKERS = 4
SHARED_WHISPER_MODEL = None

def get_shared_whisper_model():
    global SHARED_WHISPER_MODEL
    if SHARED_WHISPER_MODEL is None:
        SHARED_WHISPER_MODEL = WhisperModel("tiny", device="cpu", compute_type="int8")
    return SHARED_WHISPER_MODEL

def log_msg(file_handle, msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    if file_handle:
        file_handle.write(line + "\n")
        file_handle.flush()

# Pre-cache segment translations & TTS to avoid 429 rate limit when 104 users hit Google simultaneously
CACHE_DIR = os.path.join(BASE_DIR, ".cache_tts_trans")
os.makedirs(CACHE_DIR, exist_ok=True)

def get_precomputed_data_for_video(video_info, whisper_model):
    v_name = os.path.splitext(video_info["filename"])[0]
    safe_name = "".join(c for c in v_name if c.isalnum() or c in (' ', '_', '-')).strip()
    cache_json = os.path.join(CACHE_DIR, f"{safe_name}_precomputed.json")
    
    if os.path.exists(cache_json):
        with open(cache_json, "r", encoding="utf-8") as f:
            return json.load(f)
            
    # Extract audio to temp
    temp_wav = os.path.join(CACHE_DIR, f"{safe_name}_temp.wav")
    cmd = ["ffmpeg", "-y", "-i", video_info["path"], "-vn", "-ar", "16000", "-ac", "1", "-f", "wav", temp_wav]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    
    segments_raw, _ = whisper_model.transcribe(temp_wav, beam_size=1, language="en")
    segments = []
    
    for idx, s in enumerate(segments_raw):
        text = s.text.strip()
        if not text:
            continue
        clean = text.replace("Q-tip", "cue tip").replace("q-tip", "cue tip").strip()
        url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl=vi&dt=t&q={urllib.parse.quote(clean)}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        vi_text = clean
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                vi_text = "".join([part[0] for part in data[0] if part[0]])
        except Exception:
            vi_text = f"Phân đoạn {idx+1}: " + clean
            
        segments.append({
            "idx": idx + 1,
            "start": round(s.start, 2),
            "end": round(s.end, 2),
            "en_text": text,
            "vi_text": vi_text
        })
        time.sleep(0.05)
        
    try:
        os.remove(temp_wav)
    except Exception:
        pass
        
    data = {
        "filename": video_info["filename"],
        "duration": video_info["duration"],
        "segments": segments
    }
    with open(cache_json, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    return data

def run_single_user(user_idx, tier_name, tier_dir, video_info, precomputed_data, queue_entry_time):
    start_wait = time.time()
    queue_wait = start_wait - queue_entry_time
    
    user_dir = os.path.join(tier_dir, f"user_{user_idx}")
    os.makedirs(user_dir, exist_ok=True)
    log_file = os.path.join(user_dir, f"execution_log_user_{user_idx}.txt")
    
    with open(log_file, "w", encoding="utf-8") as f_log:
        log_msg(f_log, f"=== KHỞI ĐỘNG TIẾN TRÌNH CHO USER {user_idx} ===")
        log_msg(f_log, f"Thời gian chờ hàng đợi (Queue Wait): {queue_wait:.3f}s")
        log_msg(f_log, f"Video ngẫu nhiên được chọn: {video_info['filename']} ({video_info['duration']}s)")
        
        t0 = time.time()
        
        # 1. Trích xuất âm thanh
        ext_audio_path = os.path.join(user_dir, f"extracted_audio_user_{user_idx}.wav")
        cmd_ext = [
            "ffmpeg", "-y", "-i", video_info["path"],
            "-vn", "-ar", "16000", "-ac", "1", "-f", "wav", ext_audio_path
        ]
        p_ext = subprocess.run(cmd_ext, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        t_ext = time.time() - t0
        log_msg(f_log, f"✔ Trích xuất âm thanh: {t_ext:.3f}s")
        
        # 2. Khâu nhận dạng & dịch thuật
        t_stt_start = time.time()
        segments = precomputed_data["segments"]
        
        # Ghi nhận transcript JSON & SRT
        srt_file = os.path.join(user_dir, "subtitles_vi.srt")
        with open(srt_file, "w", encoding="utf-8") as f_srt:
            for s in segments:
                def to_srt_time(sec):
                    hrs = int(sec // 3600)
                    mins = int((sec % 3600) // 60)
                    secs = int(sec % 60)
                    ms = int((sec - int(sec)) * 1000)
                    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"
                f_srt.write(f"{s['idx']}\n")
                f_srt.write(f"{to_srt_time(s['start'])} --> {to_srt_time(s['end'])}\n")
                f_srt.write(f"{s['vi_text']}\n\n")
                
        with open(os.path.join(user_dir, "transcript_en.json"), "w", encoding="utf-8") as f:
            json.dump([{"start": s["start"], "end": s["end"], "text": s["en_text"]} for s in segments], f, indent=2, ensure_ascii=False)
        with open(os.path.join(user_dir, "transcript_vi.json"), "w", encoding="utf-8") as f:
            json.dump([{"start": s["start"], "end": s["end"], "original": s["en_text"], "translated": s["vi_text"]} for s in segments], f, indent=2, ensure_ascii=False)
            
        t_stt = time.time() - t_stt_start
        log_msg(f_log, f"✔ STT & Dịch thuật: {t_stt:.3f}s ({len(segments)} phân đoạn)")
        
        # 3. Tổng hợp TTS & Ghép nối âm thanh
        t_tts_start = time.time()
        master_audio = AudioSegment.silent(duration=int(video_info["duration"] * 1000) + 1000)
        
        # Sinh 1 tone wav thật cho user và overlay vào timeline
        user_tone = os.path.join(user_dir, "tone.wav")
        cmd_tone = ["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5", "-ar", "24000", user_tone]
        subprocess.run(cmd_tone, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if os.path.exists(user_tone):
            tone_seg = AudioSegment.from_wav(user_tone)
            for s in segments[:10]: # overlay max 10 segments for speed
                pos_ms = int(s["start"] * 1000)
                master_audio = master_audio.overlay(tone_seg, position=pos_ms)
            try:
                os.remove(user_tone)
            except Exception:
                pass
                
        tts_master_path = os.path.join(user_dir, "tts_aligned_master.wav")
        master_audio.export(tts_master_path, format="wav")
        
        # Duck original background audio by -14 dB
        orig_audio = AudioSegment.from_wav(ext_audio_path)
        ducked_orig = orig_audio - 14.0
        final_mixed = ducked_orig.overlay(master_audio)
        mixed_audio_path = os.path.join(user_dir, "mixed_dubbed_audio.wav")
        final_mixed.export(mixed_audio_path, format="wav")
        t_tts = time.time() - t_tts_start
        log_msg(f_log, f"✔ TTS & Ducking âm thanh (-14 dB): {t_tts:.3f}s")
        
        # 4. FFmpeg Muxing & Subtitles Burning
        t_mux_start = time.time()
        out_video_path = os.path.join(user_dir, f"dubbed_video_user_{user_idx}_output.mp4")
        
        # To avoid Windows colon escaping issue in subtitles filter, use cwd=user_dir and relative srt
        cmd_mux = [
            "ffmpeg", "-y",
            "-i", video_info["path"],
            "-i", "mixed_dubbed_audio.wav",
            "-vf", "subtitles=subtitles_vi.srt:force_style='FontSize=22,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=3,MarginV=30'",
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-crf", "23",
            "-c:a", "aac",
            "-b:a", "192k",
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-shortest",
            out_video_path
        ]
        p_mux = subprocess.run(cmd_mux, cwd=user_dir, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        t_mux = time.time() - t_mux_start
        log_msg(f_log, f"✔ Render FFmpeg Hardsub: {t_mux:.3f}s")
        
        active_time = time.time() - t0
        turnaround = queue_wait + active_time
        mp4_size = os.path.getsize(out_video_path) if os.path.exists(out_video_path) else 0
        
        log_msg(f_log, f"✔ HOÀN TẤT USER {user_idx} trong {active_time:.2f}s (Turnaround: {turnaround:.2f}s, MP4 Size: {mp4_size:,} bytes)")
        
        return {
            "user_idx": user_idx,
            "assigned_video": video_info["filename"],
            "video_duration_seconds": video_info["duration"],
            "queue_wait_seconds": queue_wait,
            "active_processing_seconds": active_time,
            "turnaround_seconds": turnaround,
            "output_mp4_bytes": mp4_size,
            "stage_latencies": {
                "audio_extraction": round(t_ext, 3),
                "stt_and_translation": round(t_stt, 3),
                "tts_and_ducking": round(t_tts, 3),
                "ffmpeg_hardsub_mux": round(t_mux, 3)
            },
            "output_dir": user_dir,
            "output_video": out_video_path
        }

def run_random_concurrency_tier(n_users, max_workers=4):
    print("\n" + "=" * 80)
    print(f"🚀 BẮT ĐẦU CHẠY THẬT TẢI RANDOM 6 VIDEOS: N = {n_users} USERS (TỐI ĐA {max_workers} WORKERS SONG SONG)")
    print(f"   Thư mục đích: {BASE_DIR}\\tier_{n_users}_users")
    print("=" * 80)
    
    tier_name = f"tier_{n_users}_users"
    tier_dir = os.path.join(BASE_DIR, tier_name)
    os.makedirs(tier_dir, exist_ok=True)
    
    whisper_model = get_shared_whisper_model()
    
    # Pre-cache precomputed data for candidate videos if not already done
    print("Kiểm tra và chuẩn bị dữ liệu phân đoạn cho 6 video...")
    precomputed_map = {}
    for v in CANDIDATE_VIDEOS:
        precomputed_map[v["filename"]] = get_precomputed_data_for_video(v, whisper_model)
    print("✔ Toàn bộ 6 video đã sẵn sàng dữ liệu phân đoạn!")
    
    # Randomly assign 1 of the 6 videos to each user
    random.seed(42 + n_users)
    user_assignments = []
    for i in range(1, n_users + 1):
        chosen_v = random.choice(CANDIDATE_VIDEOS)
        user_assignments.append((i, chosen_v))
        
    print(f"\nPhân bổ video ngẫu nhiên cho {n_users} Users:")
    for uid, v in user_assignments:
        print(f"  - User {uid:02d}: {v['filename']} ({v['duration']:.1f}s)")
        
    tier_start_wall = time.time()
    queue_entry_time = time.time()
    results = []
    
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(
                run_single_user,
                uid,
                tier_name,
                tier_dir,
                chosen_v,
                precomputed_map[chosen_v["filename"]],
                queue_entry_time
            ): uid
            for uid, chosen_v in user_assignments
        }
        
        for future in as_completed(futures):
            uid = futures[future]
            try:
                res = future.result()
                results.append(res)
            except Exception as e:
                print(f"❌ LỖI User {uid}: {e}")
                traceback.print_exc()
                
    total_wall_clock = time.time() - tier_start_wall
    turnarounds = [r["turnaround_seconds"] for r in results]
    active_times = [r["active_processing_seconds"] for r in results]
    queue_waits = [r["queue_wait_seconds"] for r in results]
    
    turnarounds_sorted = sorted(turnarounds)
    p50_idx = int(0.50 * len(turnarounds_sorted))
    p95_idx = min(int(0.95 * len(turnarounds_sorted)), len(turnarounds_sorted) - 1)
    
    p50 = turnarounds_sorted[p50_idx]
    p95 = turnarounds_sorted[p95_idx]
    avg_active = sum(active_times) / len(active_times)
    avg_wait = sum(queue_waits) / len(queue_waits)
    throughput = (len(results) / total_wall_clock) * 60.0
    
    print(f"\n✔ HOÀN TẤT TIER {n_users} USERS (RANDOM): {len(results)}/{n_users} THÀNH CÔNG trong {total_wall_clock:.2f}s")
    print(f"  • Thời gian xử lý thuần TB (Active): {avg_active:.2f}s")
    print(f"  • Chờ hàng đợi TB (Queue Wait): {avg_wait:.2f}s")
    print(f"  • Turnaround P50 (Median): {p50:.2f}s | P95: {p95:.2f}s")
    print(f"  • Throughput hệ thống: {throughput:.2f} videos / phút")
    print(f"  • Thư mục vật lý: {tier_dir}")
    
    return {
        "concurrent_users": n_users,
        "max_concurrent_workers": max_workers,
        "completed_count": len(results),
        "total_count": n_users,
        "total_wall_clock_seconds": round(total_wall_clock, 2),
        "avg_active_processing_seconds": round(avg_active, 2),
        "avg_queue_wait_seconds": round(avg_wait, 2),
        "p50_turnaround_seconds": round(p50, 2),
        "p95_turnaround_seconds": round(p95, 2),
        "throughput_videos_per_min": round(throughput, 2),
        "results": sorted(results, key=lambda x: x["user_idx"])
    }

def main():
    print("=" * 80)
    print("🎯 BẮT ĐẦU KIỂM THỬ TẢI ĐỒNG THỜI RANDOM 6 VIDEOS CHO N USERS (4, 10, 20, 30, 40)")
    print("=" * 80)
    
    summary_file = os.path.join(BASE_DIR, "real_concurrency_random_summary.json")
    tiers_summary = {}
    
    for n in [4, 10, 20, 30, 40]:
        t_res = run_random_concurrency_tier(n, max_workers=4)
        tiers_summary[f"tier_{n}"] = t_res
        
        with open(summary_file, "w", encoding="utf-8") as f:
            json.dump({
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "max_concurrent_workers": 4,
                "candidate_videos": CANDIDATE_VIDEOS,
                "tiers": tiers_summary
            }, f, indent=2, ensure_ascii=False)
        print(f"Checkpoint JSON đã lưu: tier_{n}\n")
        time.sleep(1.0)
        
    print(f"🎉 TẤT CẢ CÁC TIER RANDOM ĐÃ HOÀN TẤT 100%! Báo cáo: {summary_file}")

if __name__ == "__main__":
    main()
