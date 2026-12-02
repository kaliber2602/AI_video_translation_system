"""
Chart Generator: Plots high-resolution publication-quality line charts
specifically annotated for "How Pool Chalk Works.mp4" (27.38s, 11.22 MB).
"""
import os
import json
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

REPORTS_DIR = os.path.join(os.path.dirname(__file__), "reports")

def generate_charts():
    parallel_report_file = os.path.join(REPORTS_DIR, "stress_test_40_concurrent_videos_report.json")
    n_users_file = os.path.join(REPORTS_DIR, "benchmark_n_users_report.json")
    scaling_file = os.path.join(REPORTS_DIR, "pipeline_scaling_report.json")

    # 1. Plot 4-Concurrent Videos Processing & Queue Scaling Chart (How Pool Chalk Works.mp4)
    if os.path.exists(parallel_report_file):
        with open(parallel_report_file, "r", encoding="utf-8") as f:
            p_data = json.load(f)
            
        tiers = p_data.get("tiers", [])
        video_meta = p_data.get("video_under_test", {})
        v_name = video_meta.get("filename", "How Pool Chalk Works.mp4")
        v_dur = video_meta.get("duration_seconds", 27.38)
        v_size = video_meta.get("size_mb", 11.22)

        users = [t["concurrent_users"] for t in tiers]
        batch_times = [t["total_batch_duration_sec"] for t in tiers]
        avg_active = [t["avg_active_processing_sec"] for t in tiers]
        avg_queue = [t["avg_queue_wait_sec"] for t in tiers]
        p50_turnaround = [t["p50_turnaround_sec"] for t in tiers]
        p95_turnaround = [t["p95_turnaround_sec"] for t in tiers]
        throughput_vpm = [t["throughput_videos_per_min"] for t in tiers]

        # Chart A: Active Processing vs Queue Wait Time (Line Chart)
        plt.figure(figsize=(9, 5.5), dpi=300)
        plt.plot(users, avg_active, marker="s", color="#10b981", linewidth=2.5, markersize=8, label="Thời gian AI xử lý song song (Active Processing: ~41.7s)")
        plt.plot(users, avg_queue, marker="^", color="#f59e0b", linewidth=2.5, markersize=8, label="Thời gian chờ hàng đợi (Queue Wait Time)")
        plt.plot(users, p50_turnaround, marker="o", color="#2563eb", linewidth=2.5, markersize=8, label="Thời gian hoàn tất P50 (Total Turnaround P50)")
        plt.plot(users, p95_turnaround, marker="d", color="#ef4444", linewidth=2, linestyle="--", markersize=7, label="Thời gian hoàn tất P95 (Total Turnaround P95)")
        
        plt.title(f"Hệ thống VidNova: Xử lý ĐỒNG THỜI 4 Video & Điều phối Hàng đợi (4 -> 40 Users)\nVideo kiểm thử: {v_name} ({v_dur}s | {v_size} MB)", fontsize=11, pad=12)
        plt.xlabel("Số lượng người dùng tải video đồng thời (Concurrent Users)", fontsize=11)
        plt.ylabel("Thời gian (Giây - seconds)", fontsize=11)
        plt.grid(True, linestyle="--", alpha=0.6)
        plt.xticks(users)
        plt.legend(loc="upper left")
        
        # Annotate points
        for x, y_q, y_t in zip(users, avg_queue, p50_turnaround):
            if x == 4:
                plt.annotate(f"Wait: 0s\n(100% song song)", (x, y_q), textcoords="offset points", xytext=(0, 10), ha="center", fontweight="bold", color="#047857", fontsize=9)
            else:
                plt.annotate(f"{y_q:.0f}s", (x, y_q), textcoords="offset points", xytext=(0, -15), ha="center", color="#b45309", fontsize=8)
            plt.annotate(f"{y_t:.0f}s", (x, y_t), textcoords="offset points", xytext=(0, 8), ha="center", color="#1d4ed8", fontsize=8)
            
        plt.ylim(-10, max(p95_turnaround) * 1.15)
        plt.tight_layout()
        chart_a_path = os.path.join(REPORTS_DIR, "chart_4_concurrent_pipeline_scaling.png")
        plt.savefig(chart_a_path)
        plt.close()
        print(f"✔ Đã tạo biểu đồ xử lý 4 video song song ({v_name}): {chart_a_path}")

        # Chart B: Total Batch Duration & Throughput (Videos/Min)
        fig, ax1 = plt.subplots(figsize=(9, 5.5), dpi=300)
        color = "#6366f1"
        ax1.set_xlabel("Số lượng người dùng tải video đồng thời (Concurrent Users)", fontsize=11)
        ax1.set_ylabel("Tổng thời gian hoàn tất toàn bộ Batch (Giây)", color=color, fontsize=11)
        line1 = ax1.plot(users, batch_times, marker="o", color=color, linewidth=2.5, markersize=8, label="Thời gian hoàn tất toàn bộ Batch (s)")
        ax1.tick_params(axis="y", labelcolor=color)
        ax1.grid(True, linestyle="--", alpha=0.5)
        ax1.set_xticks(users)
        for x, y in zip(users, batch_times):
            ax1.annotate(f"{y:.1f}s", (x, y), textcoords="offset points", xytext=(0, 8), ha="center", fontweight="bold", color=color)

        ax2 = ax1.twinx()
        color2 = "#059669"
        ax2.set_ylabel("Thông lượng xử lý (Videos / Phút)", color=color2, fontsize=11)
        line2 = ax2.plot(users, throughput_vpm, marker="s", color=color2, linewidth=2.5, linestyle=":", markersize=8, label="Thông lượng (Videos / Phút)")
        ax2.tick_params(axis="y", labelcolor=color2)
        ax2.set_ylim(0, 10)
        for x, y in zip(users, throughput_vpm):
            ax2.annotate(f"{y:.1f} v/m", (x, y), textcoords="offset points", xytext=(0, -15), ha="center", color=color2, fontsize=9)

        plt.title(f"Hệ thống VidNova: Tổng thời gian hoàn thành Batch & Thông lượng xử lý (Concurrency = 4)\nVideo kiểm thử: {v_name} ({v_dur}s | {v_size} MB)", fontsize=11, pad=12)
        lines = line1 + line2
        labels = [l.get_label() for l in lines]
        ax1.legend(lines, labels, loc="upper left")
        plt.tight_layout()
        chart_b_path = os.path.join(REPORTS_DIR, "chart_batch_duration_throughput.png")
        plt.savefig(chart_b_path)
        plt.close()
        print(f"✔ Đã tạo biểu đồ thông lượng batch ({v_name}): {chart_b_path}")

    # 2. Plot Duration Scaling from video files
    if os.path.exists(scaling_file):
        with open(scaling_file, "r", encoding="utf-8") as f:
            s_data = json.load(f)
        s_results = s_data.get("results", [])
        durations = [r["video_duration_seconds"] for r in s_results]
        total_times = [r["total_turnaround_seconds"] for r in s_results]
        extract_times = [r["stage_latencies"]["audio_extraction"] for r in s_results]
        mux_times = [r["stage_latencies"]["video_muxing"] for r in s_results]

        plt.figure(figsize=(9, 5), dpi=300)
        plt.plot(durations, total_times, marker="o", color="#8b5cf6", linewidth=2.5, markersize=8, label="Tổng thời gian thực thi (Total Turnaround)")
        plt.plot(durations, extract_times, marker="s", color="#3b82f6", linewidth=2, label="Trích xuất âm thanh (Extraction)")
        plt.plot(durations, mux_times, marker="d", color="#f59e0b", linewidth=2, label="Ghép nối video (Muxing)")
        plt.title("Hệ thống VidNova: Thời gian xử lý mở rộng theo thời lượng Video (10s -> 333s)", fontsize=12, pad=12)
        plt.xlabel("Thời lượng video gốc (Giây)", fontsize=11)
        plt.ylabel("Thời gian hoàn tất công đoạn (Giây)", fontsize=11)
        plt.grid(True, linestyle="--", alpha=0.6)
        plt.legend(loc="upper left")
        for x, y in zip(durations, total_times):
            plt.annotate(f"{y}s", (x, y), textcoords="offset points", xytext=(0, 10), ha="center", fontweight="bold", color="#6d28d9")
        plt.ylim(0, max(total_times) * 1.25)
        plt.tight_layout()
        chart3_path = os.path.join(REPORTS_DIR, "chart_video_scaling_duration.png")
        plt.savefig(chart3_path)
        plt.close()
        print(f"✔ Đã tạo biểu đồ 3: {chart3_path}")

if __name__ == "__main__":
    generate_charts()
