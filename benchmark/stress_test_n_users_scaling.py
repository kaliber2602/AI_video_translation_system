"""
Stress Test Suite: N Concurrent Users Load Scaling Benchmark
Simulates N concurrent users (N = 4, 10, 20, 30, 40) querying the VidNova platform
simultaneously, collecting throughput (RPS), latency percentiles (P50, P95, P99),
and success/error rates.
"""
import os
import sys
import time
import json
import statistics
import threading
import requests
from concurrent.futures import ThreadPoolExecutor

BASE_URL = os.getenv("TARGET_URL", "http://localhost:8000")
OUTPUT_DIR = os.path.join(os.path.dirname(__file__), "reports")
os.makedirs(OUTPUT_DIR, exist_ok=True)

USER_LEVELS = [4, 10, 20, 30, 40]

def get_admin_token():
    url = f"{BASE_URL}/api/auth/login"
    payload = {"email": "admin@vidnova.com", "password": "Admin@123456"}
    resp = requests.post(url, json=payload, timeout=10)
    if resp.status_code == 200:
        return resp.json().get("access_token")
    raise RuntimeError(f"Admin login failed: {resp.status_code} {resp.text}")

def simulate_user_session(user_idx, token, barrier, results_list):
    """
    Simulates a realistic user interactive journey.
    Uses barrier to align request dispatch timing across all N concurrent workers.
    """
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    endpoints = [
        ("GET", f"{BASE_URL}/api/auth/me", None),
        ("GET", f"{BASE_URL}/api/videos", None),
        ("GET", f"{BASE_URL}/api/projects", None),
        ("GET", f"{BASE_URL}/api/subscriptions/plans", None),
        ("POST", f"{BASE_URL}/api/videos/1/chat", {"message": "Tóm tắt nội dung video này"}),
        ("POST", f"{BASE_URL}/api/videos/1/explain-definition", {"term": "lơ bida"}),
    ]

    # Wait for all N threads to be ready
    barrier.wait()
    
    session_times = []
    successes = 0
    failures = 0

    for method, url, body in endpoints:
        t0 = time.perf_counter()
        try:
            if method == "GET":
                r = requests.get(url, headers=headers, timeout=15)
            else:
                r = requests.post(url, headers=headers, json=body, timeout=15)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            session_times.append(dt_ms)
            if 200 <= r.status_code < 400:
                successes += 1
            else:
                failures += 1
        except Exception:
            dt_ms = (time.perf_counter() - t0) * 1000.0
            session_times.append(dt_ms)
            failures += 1

    results_list.append({
        "user_idx": user_idx,
        "latencies_ms": session_times,
        "successes": successes,
        "failures": failures,
    })

def run_stress_test_for_n(n_users, token):
    print(f"\n▶ Chạy kiểm thử với N = {n_users} người dùng đồng thời...")
    barrier = threading.Barrier(n_users)
    results_list = []
    
    t_start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=n_users) as executor:
        futures = [
            executor.submit(simulate_user_session, i, token, barrier, results_list)
            for i in range(n_users)
        ]
        for f in futures:
            f.result()
    total_duration = time.perf_counter() - t_start

    # Aggregate metrics
    all_latencies = []
    total_success = 0
    total_failure = 0

    for item in results_list:
        all_latencies.extend(item["latencies_ms"])
        total_success += item["successes"]
        total_failure += item["failures"]

    total_requests = total_success + total_failure
    rps = round(total_requests / max(total_duration, 0.001), 2)
    
    all_latencies.sort()
    avg_latency = round(statistics.mean(all_latencies), 2) if all_latencies else 0.0
    p50 = round(statistics.median(all_latencies), 2) if all_latencies else 0.0
    p95_idx = int(0.95 * len(all_latencies))
    p95 = round(all_latencies[min(p95_idx, len(all_latencies) - 1)], 2) if all_latencies else 0.0
    p99_idx = int(0.99 * len(all_latencies))
    p99 = round(all_latencies[min(p99_idx, len(all_latencies) - 1)], 2) if all_latencies else 0.0
    error_rate = round((total_failure / max(total_requests, 1)) * 100.0, 2)
    success_rate = round((total_success / max(total_requests, 1)) * 100.0, 2)

    print(f"  ✔ Hoàn tất {total_requests} requests trong {total_duration:.2f}s | Throughput: {rps} RPS")
    print(f"  ✔ Độ trễ: P50 = {p50} ms | P95 = {p95} ms | P99 = {p99} ms | Lỗi: {error_rate}%")

    return {
        "concurrent_users": n_users,
        "total_requests": total_requests,
        "total_duration_sec": round(total_duration, 2),
        "throughput_rps": rps,
        "avg_latency_ms": avg_latency,
        "p50_latency_ms": p50,
        "p95_latency_ms": p95,
        "p99_latency_ms": p99,
        "success_rate_percent": success_rate,
        "error_rate_percent": error_rate,
    }

def main():
    print("=" * 80)
    print("🚀 VIDNOVA AI - KIỂM THỬ TẢI ĐỒNG THỜI N USERS (4, 10, 20, 30, 40 USERS)")
    print("=" * 80)
    print(f"• Target URL: {BASE_URL}")

    token = get_admin_token()
    print("• Xác thực JWT Admin: Thành công.")

    suite_results = []
    for n in USER_LEVELS:
        res = run_stress_test_for_n(n, token)
        suite_results.append(res)
        time.sleep(1.0) # cooldown between runs

    report_path = os.path.join(OUTPUT_DIR, "benchmark_n_users_report.json")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump({
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "target_url": BASE_URL,
            "test_levels": USER_LEVELS,
            "results": suite_results,
        }, f, indent=2, ensure_ascii=False)

    print("\n" + "=" * 80)
    print(f"🎉 TẤT CẢ CÁC ĐỢT KIỂM THỬ ĐÃ HOÀN TẤT! Đã lưu báo cáo: {report_path}")
    print("=" * 80)

if __name__ == "__main__":
    main()
