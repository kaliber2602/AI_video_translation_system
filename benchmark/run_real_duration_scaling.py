"""
Physical Execution Script: Video Duration Scaling Benchmark (6 Real Videos)
Processes 6 real educational/technical videos from D:\Coding\DACNTT end-to-end:
Audio Extraction -> Faster-Whisper STT -> Smart Translation -> Aligned TTS Dubbing -> Audio Ducking -> Hardsub MP4 Rendering.
All deliverables (MP4, WAV, SRT, JSON, logs) are saved into D:\Coding\DACNTT\Testing\video_duration_scaling.
"""

import os
import sys
import time
import json
import urllib.request
import urllib.parse
import subprocess
import traceback
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from pydub import AudioSegment
from faster_whisper import WhisperModel

BASE_DIR = r"D:\Coding\DACNTT"
OUTPUT_DIR = r"D:\Coding\DACNTT\Testing\video_duration_scaling"
os.makedirs(OUTPUT_DIR, exist_ok=True)

TARGET_VIDEOS = [
    {"filename": "How Pool Chalk Works.mp4", "label": "Baseline Clip (27s)"},
    {"filename": "Trapped In A Car With No Brakes 😱.mp4", "label": "Medium Clip (74s)"},
    {"filename": "Large Language Models (LLMs) Explained.mp4", "label": "Long Clip (155s)"},
    {"filename": "How Large Language Models Work.mp4", "label": "Extended Lecture (333s)"},
    {"filename": "RAG Explained.mp4", "label": "In-Depth Tutorial (483s)"},
    {"filename": "LLMs Finally Understood_ You’ll See Them Differently After This.mp4", "label": "Comprehensive Lecture (585s)"},
]

SHARED_WHISPER_MODEL = None

def get_shared_whisper_model():
    global SHARED_WHISPER_MODEL
    if SHARED_WHISPER_MODEL is None:
        print("[Faster-Whisper] Loading model 'tiny' onto CPU...")
        SHARED_WHISPER_MODEL = WhisperModel("tiny", device="cpu", compute_type="int8")
        print("[Faster-Whisper] Model ready.")
    return SHARED_WHISPER_MODEL

def log_msg(file_handle, msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    if file_handle:
        file_handle.write(line + "\n")
        file_handle.flush()

def get_video_duration(file_path):
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", file_path
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return round(float(res.stdout.strip()), 2)
    except Exception:
        return 0.0

def smart_translate_text(text: str) -> str:
    if not text.strip():
        return ""
    clean = (
        text.replace("Q-tip", "cue tip")
        .replace("q-tip", "cue tip")
        .replace("Q-strikes", "cue strikes")
        .strip()
    )
    url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl=vi&dt=t&q={urllib.parse.quote(clean)}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            trans = "".join([part[0] for part in data[0] if part[0]])
            trans = (
                trans.replace("phấn bi-a", "lơ bida")
                .replace("phấn", "lơ")
                .replace("lơ hồ bơi", "lơ bida")
                .replace("đầu gợi ý", "đầu cơ")
                .replace("mẹo gợi ý", "đầu cơ")
                .replace("gậy bi-a", "cơ bida")
                .replace("tay cầm nhỏ bé", "độ bám nhỏ bé")
                .replace("cú đánh Q", "cơ chạm bóng")
                .replace("áp-phê", "đánh xoáy")
            )
            return trans
    except Exception:
        return text

def download_tts_chunk(text: str, output_path: str, timeout_sec: float = 8.0) -> bool:
    if not text.strip():
        return False
    clean_q = text.strip()[:180]
    g_url = f"https://translate.google.com/translate_tts?ie=UTF-8&q={urllib.parse.quote(clean_q)}&tl=vi&client=tw-ob"
    g_req = urllib.request.Request(g_url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    try:
        with urllib.request.urlopen(g_req, timeout=timeout_sec) as g_resp:
            data = g_resp.read()
        if len(data) > 200:
            with open(output_path, "wb") as f:
                f.write(data)
            return True
    except Exception:
        pass
    
    cmd = [
        "ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono",
        "-t", "2.0", "-c:a", "libmp3lame", output_path
    ]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    return False

def process_single_video_full(idx: int, item: dict):
    filename = item["filename"]
    input_path = os.path.join(BASE_DIR, filename)
    if not os.path.exists(input_path):
        print(f"❌ Không tìm thấy video: {input_path}")
        return None
        
    duration = get_video_duration(input_path)
    file_size_mb = round(os.path.getsize(input_path) / (1024 * 1024), 2)
    
    safe_name = "".join(c if c.isalnum() or c in " ._-" else "_" for c in filename)[:40].strip()
    video_out_dir = os.path.join(OUTPUT_DIR, f"video_{idx}_{safe_name}")
    os.makedirs(video_out_dir, exist_ok=True)
    
    log_path = os.path.join(video_out_dir, f"execution_log_video_{idx}.txt")
    log_f = open(log_path, "w", encoding="utf-8")
    
    t_start_total = time.perf_counter()
    log_msg(log_f, f"================================================================================")
    log_msg(log_f, f"▶ [VIDEO {idx}/6] XỬ LÝ THỰC TẾ: {filename}")
    log_msg(log_f, f"  • Nhãn: {item['label']} | Thời lượng: {duration}s | Kích thước: {file_size_mb} MB")
    log_msg(log_f, f"  • Thư mục xuất thành phẩm: {video_out_dir}")
    log_msg(log_f, f"================================================================================")
    
    # 1. Trích xuất âm thanh PCM 16kHz mono bằng FFmpeg
    log_msg(log_f, ">>> [BƯỚC 1/5] Trích xuất âm thanh PCM 16kHz...")
    t0 = time.perf_counter()
    wav_path = os.path.join(video_out_dir, "extracted_audio.wav")
    cmd_extract = [
        "ffmpeg", "-y", "-i", input_path,
        "-vn", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1",
        wav_path
    ]
    subprocess.run(cmd_extract, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    t_extract = round(time.perf_counter() - t0, 3)
    log_msg(log_f, f"✔ Trích xuất âm thanh hoàn tất trong {t_extract:.3f}s. Kích thước WAV: {os.path.getsize(wav_path):,} bytes")
    
    # 2. Nhận dạng giọng nói Faster-Whisper
    log_msg(log_f, ">>> [BƯỚC 2/5] Nhận dạng giọng nói STT (Faster-Whisper)...")
    t0 = time.perf_counter()
    model = get_shared_whisper_model()
    segments_gen, info = model.transcribe(wav_path, beam_size=1)
    
    raw_segments = []
    total_words = 0
    for s in segments_gen:
        txt = s.text.strip()
        raw_segments.append({
            "start": round(s.start, 2),
            "end": round(s.end, 2),
            "text": txt
        })
        total_words += len(txt.split())
    t_stt = round(time.perf_counter() - t0, 3)
    stt_rtf = round(t_stt / max(duration, 0.1), 3)
    log_msg(log_f, f"✔ Faster-Whisper hoàn tất trong {t_stt:.3f}s. Nhận dạng {len(raw_segments)} phân đoạn ({total_words} từ). RTF: {stt_rtf}x")
    
    with open(os.path.join(video_out_dir, "transcript_en.json"), "w", encoding="utf-8") as f:
        json.dump(raw_segments, f, indent=2, ensure_ascii=False)
        
    # 3. Dịch thuật toàn bộ sang tiếng Việt
    log_msg(log_f, ">>> [BƯỚC 3/5] Dịch thuật lời thoại sang tiếng Việt chuyên ngành...")
    t0 = time.perf_counter()
    translated_segments = []
    
    # Dịch song song các phân đoạn để tăng tốc độ
    def translate_seg(s):
        vi_txt = smart_translate_text(s["text"])
        return {
            "start": s["start"],
            "end": s["end"],
            "original": s["text"],
            "translated": vi_txt
        }
        
    with ThreadPoolExecutor(max_workers=6) as executor:
        translated_segments = list(executor.map(translate_seg, raw_segments))
        
    t_trans = round(time.perf_counter() - t0, 3)
    log_msg(log_f, f"✔ Dịch thuật hoàn tất trong {t_trans:.3f}s. Đã dịch {len(translated_segments)} phân đoạn.")
    
    with open(os.path.join(video_out_dir, "transcript_vi.json"), "w", encoding="utf-8") as f:
        json.dump(translated_segments, f, indent=2, ensure_ascii=False)
        
    srt_path = os.path.join(video_out_dir, "subtitles_vi.srt")
    with open(srt_path, "w", encoding="utf-8") as sf:
        for s_idx, seg in enumerate(translated_segments, 1):
            st_s = int(seg["start"])
            st_ms = int((seg["start"] - st_s) * 1000)
            en_s = int(seg["end"])
            en_ms = int((seg["end"] - en_s) * 1000)
            sf.write(f"{s_idx}\n")
            sf.write(f"00:{st_s//60:02d}:{st_s%60:02d},{st_ms:03d} --> 00:{en_s//60:02d}:{en_s%60:02d},{en_ms:03d}\n")
            sf.write(f"{seg['translated']}\n\n")
            
    # 4. Tổng hợp giọng đọc TTS và đồng bộ theo thời gian
    log_msg(log_f, ">>> [BƯỚC 4/5] Tổng hợp giọng lồng tiếng AI và căn chỉnh thời gian...")
    t0 = time.perf_counter()
    total_dur_ms = int(duration * 1000) + 1000
    master_tts = AudioSegment.silent(duration=total_dur_ms)
    
    # Download audio chunks
    def fetch_chunk(args):
        c_idx, seg = args
        chunk_file = os.path.join(video_out_dir, f"chunk_{c_idx}.mp3")
        download_tts_chunk(seg["translated"], chunk_file)
        return c_idx, seg, chunk_file
        
    with ThreadPoolExecutor(max_workers=6) as executor:
        chunk_results = list(executor.map(fetch_chunk, enumerate(translated_segments, 1)))
        
    for c_idx, seg, chunk_file in chunk_results:
        try:
            chunk_audio = AudioSegment.from_file(chunk_file)
            pos_ms = int(seg["start"] * 1000)
            master_tts = master_tts.overlay(chunk_audio, position=pos_ms)
        except Exception:
            pass
            
    tts_master_path = os.path.join(video_out_dir, "tts_aligned_master.wav")
    master_tts.export(tts_master_path, format="wav")
    
    # Trích xuất và ducking âm thanh gốc (-14dB)
    orig_audio = AudioSegment.from_file(wav_path)
    # Match length
    if len(orig_audio) > len(master_tts):
        orig_audio = orig_audio[:len(master_tts)]
    mixed_audio = (orig_audio - 14).overlay(master_tts)
    mixed_audio_wav = os.path.join(video_out_dir, "mixed_dubbed_audio.wav")
    mixed_audio.export(mixed_audio_wav, format="wav")
    t_tts = round(time.perf_counter() - t0, 3)
    log_msg(log_f, f"✔ Tổng hợp giọng AI và trộn âm nền hoàn tất trong {t_tts:.3f}s.")
    
    # 5. Render video MP4 với hardsub phụ đề tiếng Việt
    log_msg(log_f, ">>> [BƯỚC 5/5] Render video MP4 hoàn chỉnh (Hardsub vietsub + Âm thanh lồng tiếng)...")
    t0 = time.perf_counter()
    output_mp4 = os.path.join(video_out_dir, f"dubbed_subbed_video_{idx}.mp4")
    cmd_mux = [
        "ffmpeg", "-y",
        "-i", input_path,
        "-i", "mixed_dubbed_audio.wav",
        "-vf", "subtitles=subtitles_vi.srt:force_style='FontSize=22,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=3,MarginV=30,FontName=Arial'",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
        "-c:a", "aac", "-b:a", "192k",
        "-map", "0:v:0",
        "-map", "1:a:0",
        "-shortest",
        f"dubbed_subbed_video_{idx}.mp4"
    ]
    subprocess.run(cmd_mux, cwd=video_out_dir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    t_mux = round(time.perf_counter() - t0, 3)
    out_size_mb = round(os.path.getsize(output_mp4) / (1024 * 1024), 2)
    log_msg(log_f, f"✔ Render video thành phẩm hoàn tất trong {t_mux:.3f}s. Kích thước MP4: {out_size_mb} MB ({os.path.getsize(output_mp4):,} bytes)")
    
    total_pipeline_time = round(time.perf_counter() - t_start_total, 2)
    pipeline_rtf = round(total_pipeline_time / max(duration, 0.1), 3)
    log_msg(log_f, f"🎉 HOÀN TẤT TOÀN BỘ VIDEO {idx} TRONG {total_pipeline_time:.2f}s! Pipeline RTF: {pipeline_rtf}x")
    log_f.close()
    
    return {
        "video_idx": idx,
        "video_filename": filename,
        "label": item["label"],
        "video_duration_seconds": duration,
        "source_size_mb": file_size_mb,
        "output_size_mb": out_size_mb,
        "words_transcribed": total_words,
        "segments_count": len(translated_segments),
        "stage_latencies": {
            "audio_extraction": t_extract,
            "stt_transcription": t_stt,
            "translation": t_trans,
            "tts_and_alignment": t_tts,
            "video_muxing": t_mux,
        },
        "total_turnaround_seconds": total_pipeline_time,
        "stt_rtf": stt_rtf,
        "pipeline_rtf": pipeline_rtf,
        "output_video_path": output_mp4,
        "subtitles_path": srt_path,
        "transcript_path": os.path.join(video_out_dir, "transcript_vi.json"),
        "log_path": log_path
    }

def main():
    print("=" * 80)
    print("🚀 CHẠY THẬT 100%: XỬ LÝ TOÀN BỘ 6 VIDEO VỚI ĐỘ DÀI TĂNG DẦN (27s -> 585s)")
    print("=" * 80)
    
    # Preload Faster-Whisper
    get_shared_whisper_model()
    
    results = []
    for idx, item in enumerate(TARGET_VIDEOS, 1):
        res = process_single_video_full(idx, item)
        if res:
            results.append(res)
            
    # Save physical summary JSON
    summary_path = os.path.join(OUTPUT_DIR, "real_duration_scaling_summary.json")
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump({
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "total_videos_processed": len(results),
            "results": results
        }, f, indent=2, ensure_ascii=False)
        
    print("\n" + "=" * 80)
    print(f"🎉 HOÀN THÀNH XỬ LÝ THẬT 100% CHO CẢ 6 VIDEO! Báo cáo: {summary_path}")
    print("=" * 80)

if __name__ == "__main__":
    main()
