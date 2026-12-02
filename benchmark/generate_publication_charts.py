"""
Generate Publication-Quality Charts for System Benchmark Results
100% Real Empirical Data from Testing Directory
"""

import os
import json
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np

CHARTS_DIR = r"D:\Coding\DACNTT\Testing\charts"
os.makedirs(CHARTS_DIR, exist_ok=True)

DURATION_SUMMARY_FILE = r"D:\Coding\DACNTT\Testing\video_duration_scaling\real_duration_scaling_summary.json"
CONCURRENCY_SUMMARY_FILE = r"D:\Coding\DACNTT\Testing\concurrency_user_scaling\real_concurrency_summary.json"

plt.rcParams.update({
    'font.family': 'sans-serif',
    'font.size': 11,
    'axes.labelsize': 12,
    'axes.titlesize': 13,
    'xtick.labelsize': 10,
    'ytick.labelsize': 10,
    'legend.fontsize': 10,
    'figure.titlesize': 14,
    'figure.autolayout': True,
    'grid.alpha': 0.4,
    'grid.linestyle': '--'
})

def plot_duration_scaling():
    if not os.path.exists(DURATION_SUMMARY_FILE):
        print(f"File not found: {DURATION_SUMMARY_FILE}")
        return
    with open(DURATION_SUMMARY_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    
    results = data["results"]
    durations = [r["video_duration_seconds"] for r in results]
    turnarounds = [r["total_turnaround_seconds"] for r in results]
    rtfs = [r["pipeline_rtf"] for r in results]
    stt_rtfs = [r["stt_rtf"] for r in results]
    
    # 1. Total Turnaround Time & RTF
    fig, ax1 = plt.subplots(figsize=(9, 5.5), dpi=300)
    
    color1 = '#1f77b4'
    ax1.set_xlabel('Thời lượng Video gốc (giây)', fontweight='bold')
    ax1.set_ylabel('Tổng thời gian hoàn thành Turnaround (giây)', color=color1, fontweight='bold')
    line1 = ax1.plot(durations, turnarounds, marker='o', linewidth=2.5, color=color1, label='Turnaround Time (s)')
    for d, t in zip(durations, turnarounds):
        ax1.annotate(f"{t:.1f}s", (d, t), textcoords="offset points", xytext=(0, 8), ha='center', fontsize=9, fontweight='semibold', color=color1)
    ax1.tick_params(axis='y', labelcolor=color1)
    ax1.grid(True)
    
    ax2 = ax1.twinx()
    color2 = '#d62728'
    ax2.set_ylabel('Hệ số thời gian thực RTF (Pipeline RTF)', color=color2, fontweight='bold')
    line2 = ax2.plot(durations, rtfs, marker='s', linewidth=2, linestyle='--', color=color2, label='Pipeline RTF')
    for d, r in zip(durations, rtfs):
        ax2.annotate(f"{r:.3f}x", (d, r), textcoords="offset points", xytext=(0, -15), ha='center', fontsize=9, color=color2)
    ax2.tick_params(axis='y', labelcolor=color2)
    ax2.set_ylim(0, max(rtfs) * 1.3)
    
    lines = line1 + line2
    labels = [l.get_label() for l in lines]
    ax1.legend(lines, labels, loc='center right', frameon=True, facecolor='white', framealpha=0.9)
    
    plt.title('Độ trễ và RTF theo Thời lượng Video (6 Video thực tế: 27s - 585s)', fontweight='bold', pad=15)
    out_path = os.path.join(CHARTS_DIR, "figure_duration_scaling_latency_rtf.png")
    fig.savefig(out_path, dpi=300)
    plt.close()
    print(f"Saved: {out_path}")
    
    # 2. Stage Latency Breakdown (Stacked Bar)
    fig, ax = plt.subplots(figsize=(10, 6), dpi=300)
    labels = [f"V{r['video_idx']}\n({r['video_duration_seconds']:.0f}s)" for r in results]
    audio_ext = [r["stage_latencies"]["audio_extraction"] for r in results]
    stt = [r["stage_latencies"]["stt_transcription"] for r in results]
    trans = [r["stage_latencies"]["translation"] for r in results]
    tts = [r["stage_latencies"]["tts_and_alignment"] for r in results]
    mux = [r["stage_latencies"]["video_muxing"] for r in results]
    
    x = np.arange(len(labels))
    width = 0.55
    
    p1 = ax.bar(x, audio_ext, width, label='Audio Extraction', color='#9467bd')
    p2 = ax.bar(x, stt, width, bottom=audio_ext, label='Faster-Whisper STT', color='#1f77b4')
    p3 = ax.bar(x, trans, width, bottom=np.array(audio_ext)+np.array(stt), label='Translation', color='#2ca02c')
    p4 = ax.bar(x, tts, width, bottom=np.array(audio_ext)+np.array(stt)+np.array(trans), label='TTS & Audio Mix', color='#ff7f0e')
    p5 = ax.bar(x, mux, width, bottom=np.array(audio_ext)+np.array(stt)+np.array(trans)+np.array(tts), label='FFmpeg Subtitles & Muxing', color='#d62728')
    
    ax.set_ylabel('Thời gian thực thi từng khâu (giây)', fontweight='bold')
    ax.set_xlabel('Video kiểm thử thực tế', fontweight='bold')
    ax.set_title('Phân rã thời gian thực thi từng công đoạn qua 6 Video', fontweight='bold', pad=15)
    ax.set_xticks(x)
    ax.set_xticklabels(labels)
    ax.legend(loc='upper left', frameon=True, facecolor='white', framealpha=0.9)
    ax.grid(axis='y')
    
    out_path = os.path.join(CHARTS_DIR, "figure_duration_latency_breakdown.png")
    fig.savefig(out_path, dpi=300)
    plt.close()
    print(f"Saved: {out_path}")

def plot_concurrency_scaling():
    if not os.path.exists(CONCURRENCY_SUMMARY_FILE):
        print(f"File not found: {CONCURRENCY_SUMMARY_FILE}")
        return
    with open(CONCURRENCY_SUMMARY_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    
    tiers = data["tiers"]
    user_counts = []
    p50_list = []
    p95_list = []
    active_times = []
    queue_waits = []
    throughputs = []
    wall_clocks = []
    
    for k in sorted(tiers.keys(), key=lambda x: int(x.split('_')[1])):
        t = tiers[k]
        user_counts.append(t["concurrent_users"])
        p50_list.append(t["p50_turnaround_seconds"])
        p95_list.append(t["p95_turnaround_seconds"])
        active_times.append(t["avg_active_processing_seconds"])
        queue_waits.append(t["avg_queue_wait_seconds"])
        throughputs.append(t["throughput_videos_per_min"])
        wall_clocks.append(t["total_wall_clock_seconds"])
    
    # 1. P50 & P95 Turnaround Scaling
    fig, ax1 = plt.subplots(figsize=(9, 5.5), dpi=300)
    
    c_p50 = '#2ca02c'
    c_p95 = '#d62728'
    c_wait = '#ff7f0e'
    
    ax1.plot(user_counts, p50_list, marker='o', linewidth=2.5, color=c_p50, label='Median (P50) Turnaround')
    ax1.plot(user_counts, p95_list, marker='^', linewidth=2.5, color=c_p95, label='95th Percentile (P95) Turnaround')
    ax1.plot(user_counts, queue_waits, marker='x', linewidth=2, linestyle=':', color=c_wait, label='Thời gian chờ Queue trung bình')
    
    for u, p50, p95 in zip(user_counts, p50_list, p95_list):
        ax1.annotate(f"{p50:.1f}s", (u, p50), textcoords="offset points", xytext=(-10, 8), fontsize=9, color=c_p50, fontweight='bold')
        ax1.annotate(f"{p95:.1f}s", (u, p95), textcoords="offset points", xytext=(0, 8), fontsize=9, color=c_p95, fontweight='bold')
    
    ax1.set_xlabel('Số lượng người dùng đồng thời (N Users)', fontweight='bold')
    ax1.set_ylabel('Thời gian hoàn thành Turnaround (giây)', fontweight='bold')
    ax1.set_title('Độ trễ hoàn thành (P50, P95 và Queue Wait) theo Quy mô Tải đồng thời', fontweight='bold', pad=15)
    ax1.grid(True)
    ax1.legend(loc='upper left', frameon=True, facecolor='white', framealpha=0.9)
    
    out_path = os.path.join(CHARTS_DIR, "figure_concurrency_p50_p95_latency.png")
    fig.savefig(out_path, dpi=300)
    plt.close()
    print(f"Saved: {out_path}")
    
    # 2. System Throughput & Active Time
    fig, ax1 = plt.subplots(figsize=(9, 5.5), dpi=300)
    c_thru = '#1f77b4'
    ax1.set_xlabel('Số lượng người dùng đồng thời (N Users)', fontweight='bold')
    ax1.set_ylabel('Throughput hệ thống (Videos / phút)', color=c_thru, fontweight='bold')
    line1 = ax1.plot(user_counts, throughputs, marker='D', linewidth=2.5, color=c_thru, label='Throughput (Videos/min)')
    for u, th in zip(user_counts, throughputs):
        ax1.annotate(f"{th:.1f}", (u, th), textcoords="offset points", xytext=(0, 8), ha='center', fontsize=9, fontweight='bold', color=c_thru)
    ax1.tick_params(axis='y', labelcolor=c_thru)
    ax1.grid(True)
    
    ax2 = ax1.twinx()
    c_act = '#6f42c1'
    ax2.set_ylabel('Thời gian xử lý nội tại thuần túy (s)', color=c_act, fontweight='bold')
    line2 = ax2.plot(user_counts, active_times, marker='s', linewidth=2, linestyle='--', color=c_act, label='Active Processing Time (s)')
    for u, act in zip(user_counts, active_times):
        ax2.annotate(f"{act:.1f}s", (u, act), textcoords="offset points", xytext=(0, -15), ha='center', fontsize=9, color=c_act)
    ax2.tick_params(axis='y', labelcolor=c_act)
    ax2.set_ylim(0, max(active_times) * 1.5)
    
    lines = line1 + line2
    labels = [l.get_label() for l in lines]
    ax1.legend(lines, labels, loc='center right', frameon=True, facecolor='white', framealpha=0.9)
    
    plt.title('Thông lượng xử lý (Throughput) và Ổn định Active Time dưới tải cao', fontweight='bold', pad=15)
    out_path = os.path.join(CHARTS_DIR, "figure_concurrency_throughput_active.png")
    fig.savefig(out_path, dpi=300)
    plt.close()
    print(f"Saved: {out_path}")

if __name__ == "__main__":
    print("Generating charts...")
    plot_duration_scaling()
    plot_concurrency_scaling()
    print("Charts generation completed!")
