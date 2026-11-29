import os
import json
import subprocess
import urllib.request
import urllib.parse
from pydub import AudioSegment
from faster_whisper import WhisperModel

INPUT_VIDEO = r"D:\Coding\DACNTT\How Pool Chalk Works.mp4"
TEST_DIR = r"D:\Coding\DACNTT\Testing\test_dubbed_verify"
os.makedirs(TEST_DIR, exist_ok=True)

print("=== BƯỚC 1: NHẬN DẠNG GIỌNG NÓI BẰNG FASTER-WHISPER ===")
model = WhisperModel("tiny", device="cpu", compute_type="int8")
segments_gen, _ = model.transcribe(INPUT_VIDEO, beam_size=1)

raw_segments = []
for s in segments_gen:
    raw_segments.append({
        "start": round(s.start, 2),
        "end": round(s.end, 2),
        "text": s.text.strip()
    })
print(f"Nhận dạng thành công {len(raw_segments)} phân đoạn lời thoại.")

print("\n=== BƯỚC 2: DỊCH THUẬT NGỮ CẢNH CHÍNH XÁC KÈM TỪ ĐIỂN CHUYÊN NGÀNH ===")
def translate_text(text):
    clean = text.replace("Q-tip", "cue tip").replace("Q-strikes", "cue strikes")
    url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl=vi&dt=t&q={urllib.parse.quote(clean)}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            trans = "".join([part[0] for part in data[0] if part[0]])
            trans = (
                trans.replace("phấn bi-a", "lơ bida")
                .replace("phấn", "lơ")
                .replace("đầu gợi ý", "đầu cơ")
                .replace("mẹo gợi ý", "đầu cơ")
                .replace("gậy bi-a", "cơ bida")
                .replace("lơ hồ bơi", "lơ bida")
            )
            return trans
    except Exception as e:
        print(f"Lỗi dịch mạng: {e}")
        return text

translated = []
for s in raw_segments:
    vi = translate_text(s["text"])
    translated.append({
        "start": s["start"],
        "end": s["end"],
        "original": s["text"],
        "translated": vi
    })
    print(f"[{s['start']}s -> {s['end']}s]")
    print(f"  EN: {s['text']}")
    print(f"  VI: {vi}")

# Lưu transcript và SRT
transcript_vi_path = os.path.join(TEST_DIR, "transcript_vi.json")
with open(transcript_vi_path, "w", encoding="utf-8") as f:
    json.dump(translated, f, indent=2, ensure_ascii=False)

srt_path = os.path.join(TEST_DIR, "subtitles_vi.srt")
with open(srt_path, "w", encoding="utf-8") as sf:
    for idx, seg in enumerate(translated, 1):
        st_s = int(seg["start"])
        st_ms = int((seg["start"] - st_s) * 1000)
        en_s = int(seg["end"])
        en_ms = int((seg["end"] - en_s) * 1000)
        sf.write(f"{idx}\n")
        sf.write(f"00:{st_s//60:02d}:{st_s%60:02d},{st_ms:03d} --> 00:{en_s//60:02d}:{en_s%60:02d},{en_ms:03d}\n")
        sf.write(f"{seg['translated']}\n\n")

print("\n=== BƯỚC 3: TỔNG HỢP GIỌNG NÓI AI VÀ ĐỒNG BỘ THỜI GIAN ===")
total_dur_ms = int(27.4 * 1000)
master_tts = AudioSegment.silent(duration=total_dur_ms)

for idx, seg in enumerate(translated, 1):
    txt = seg["translated"]
    g_url = f"https://translate.google.com/translate_tts?ie=UTF-8&q={urllib.parse.quote(txt)}&tl=vi&client=tw-ob"
    g_req = urllib.request.Request(g_url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    chunk_f = os.path.join(TEST_DIR, f"chunk_{idx}.mp3")
    with urllib.request.urlopen(g_req, timeout=10) as g_resp:
        with open(chunk_f, "wb") as cf:
            cf.write(g_resp.read())
    chunk_audio = AudioSegment.from_file(chunk_f)
    pos_ms = int(seg["start"] * 1000)
    master_tts = master_tts.overlay(chunk_audio, position=pos_ms)
    print(f"Đã tạo audio phân đoạn {idx} ({len(chunk_audio)/1000:.2f}s) tại mốc {seg['start']}s.")

# Trích xuất âm thanh gốc và trộn
orig_audio_path = os.path.join(TEST_DIR, "orig_audio.wav")
subprocess.run(
    ["ffmpeg", "-y", "-i", INPUT_VIDEO, "-vn", "-acodec", "pcm_s16le", orig_audio_path],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True
)
orig_audio = AudioSegment.from_file(orig_audio_path)
# Giảm âm thanh gốc xuống -14dB và phủ giọng lồng tiếng lên
mixed_audio = (orig_audio - 14).overlay(master_tts)
mixed_audio_path = os.path.join(TEST_DIR, "mixed_dubbed_audio.wav")
mixed_audio.export(mixed_audio_path, format="wav")
print(f"Trộn âm thanh lồng tiếng + âm thanh nền gốc xong: {os.path.getsize(mixed_audio_path):,} bytes")

print("\n=== BƯỚC 4: RENDER VIDEO VỚI PHỤ ĐỀ HARDSUB VÀ ÂM THANH LỒNG TIẾNG ===")
output_mp4 = os.path.join(TEST_DIR, "final_dubbed_subbed_video.mp4")
cmd_render = [
    "ffmpeg", "-y",
    "-i", INPUT_VIDEO,
    "-i", "mixed_dubbed_audio.wav",
    "-vf", "subtitles=subtitles_vi.srt:force_style='FontSize=22,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=3,MarginV=30,FontName=Arial'",
    "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
    "-c:a", "aac", "-b:a", "192k",
    "-map", "0:v:0",
    "-map", "1:a:0",
    "final_dubbed_subbed_video.mp4"
]
res = subprocess.run(cmd_render, cwd=TEST_DIR, capture_output=True, text=True)
if res.returncode == 0:
    print(f"\n🎉 THÀNH CÔNG! Video thành phẩm hoàn tất: {output_mp4} ({os.path.getsize(output_mp4):,} bytes)")
else:
    print(f"❌ Lỗi render FFmpeg: {res.stderr}")
